"""Deterministic driver analysis over the metrics panel. Pure stdlib.

Everything here is computed *before* the insight agent runs — the LLM writes
prose from these numbers, it never invents them.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone

from . import config

OUTCOME_KEYS = [
    "pses_psych_healthy_pct", "pses_high_stress_pct",
    "pses_emotional_exhaustion_pct", "pses_harassment_pct",
    "pses_job_satisfaction_pct", "eap_utilization_pct", "avg_sick_days",
]
DRIVER_KEYS = ["headcount"]


def latest_panel(conn, metric_keys: list[str] | None = None) -> dict[str, dict]:
    """{agency_id: {metric_key: value}} using each agency's latest period."""
    keys = metric_keys or (OUTCOME_KEYS + DRIVER_KEYS)
    placeholders = ",".join("?" for _ in keys)
    rows = conn.execute(
        f"SELECT agency_id, metric_key, value FROM v_latest_outcomes "
        f"WHERE metric_key IN ({placeholders})", keys).fetchall()
    panel: dict[str, dict] = {}
    for r in rows:
        panel.setdefault(r["agency_id"], {})[r["metric_key"]] = r["value"]
    return panel


def series_for(conn, metric_key: str, period: str) -> dict[str, float]:
    rows = conn.execute(
        "SELECT agency_id, value FROM metrics WHERE metric_key = ? AND period = ? "
        "AND agency_id IS NOT NULL AND status <> 'rejected'",
        (metric_key, period)).fetchall()
    return {r["agency_id"]: r["value"] for r in rows}


def pearson(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 5:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    if sxx <= 0 or syy <= 0:
        return None
    return sxy / math.sqrt(sxx * syy)


def spearman(xs: list[float], ys: list[float]) -> float | None:
    def ranks(vals):
        order = sorted(range(len(vals)), key=lambda i: vals[i])
        rank = [0.0] * len(vals)
        i = 0
        while i < len(order):
            j = i
            while j + 1 < len(order) and vals[order[j + 1]] == vals[order[i]]:
                j += 1
            avg = (i + j) / 2 + 1
            for k in range(i, j + 1):
                rank[order[k]] = avg
            i = j + 1
        return rank
    if len(xs) < 5:
        return None
    return pearson(ranks(xs), ranks(ys))


def ols(y: list[float], X: list[list[float]]) -> dict | None:
    """Tiny OLS via normal equations with an intercept. X: rows of predictors."""
    n = len(y)
    if n == 0 or n <= len(X[0]) + 1:
        return None
    k = len(X[0]) + 1
    A = [[1.0] + list(map(float, row)) for row in X]
    # Build normal equations AtA beta = Aty
    AtA = [[sum(A[r][i] * A[r][j] for r in range(n)) for j in range(k)] for i in range(k)]
    Aty = [sum(A[r][i] * y[r] for r in range(n)) for i in range(k)]
    # Gaussian elimination with partial pivoting
    M = [AtA[i] + [Aty[i]] for i in range(k)]
    for col in range(k):
        pivot = max(range(col, k), key=lambda r: abs(M[r][col]))
        if abs(M[pivot][col]) < 1e-12:
            return None
        M[col], M[pivot] = M[pivot], M[col]
        div = M[col][col]
        M[col] = [v / div for v in M[col]]
        for r in range(k):
            if r != col and M[r][col] != 0:
                factor = M[r][col]
                M[r] = [rv - factor * cv for rv, cv in zip(M[r], M[col])]
    beta = [M[i][k] for i in range(k)]
    yhat = [sum(b * a for b, a in zip(beta, A[r])) for r in range(n)]
    my = sum(y) / n
    ss_res = sum((yi - yh) ** 2 for yi, yh in zip(y, yhat))
    ss_tot = sum((yi - my) ** 2 for yi in y)
    r2 = 1 - ss_res / ss_tot if ss_tot > 0 else None
    return {"intercept": beta[0], "coefs": beta[1:], "r2": r2, "n": n}


def movers(conn, metric_key: str, p_from: str, p_to: str, top: int = 10) -> list[dict]:
    a, b = series_for(conn, metric_key, p_from), series_for(conn, metric_key, p_to)
    deltas = [{"agency_id": k, "from": a[k], "to": b[k], "delta": round(b[k] - a[k], 1)}
              for k in a.keys() & b.keys()]
    deltas.sort(key=lambda d: d["delta"])
    return deltas[:top] + deltas[-top:] if len(deltas) > 2 * top else deltas


def league_table(conn, metric_key: str, top: int = 10) -> dict:
    rows = conn.execute(
        """SELECT v.agency_id, a.name_en, v.period, v.value
           FROM v_latest_outcomes v JOIN agencies a ON a.agency_id = v.agency_id
           WHERE v.metric_key = ? ORDER BY v.value""", (metric_key,)).fetchall()
    items = [dict(r) for r in rows]
    return {"metric_key": metric_key, "n": len(items),
            "lowest": items[:top], "highest": items[-top:]}


def correlation_screen(conn) -> list[dict]:
    panel = latest_panel(conn)
    out = []
    keys = [k for k in OUTCOME_KEYS + DRIVER_KEYS
            if sum(1 for v in panel.values() if k in v) >= 5]
    for i, k1 in enumerate(keys):
        for k2 in keys[i + 1:]:
            common = [aid for aid in panel if k1 in panel[aid] and k2 in panel[aid]]
            if len(common) < 5:
                continue
            xs = [panel[a][k1] for a in common]
            ys = [panel[a][k2] for a in common]
            # Size is heavy-tailed; correlate against log-headcount.
            if k1 == "headcount":
                xs = [math.log10(max(x, 1)) for x in xs]
            if k2 == "headcount":
                ys = [math.log10(max(y, 1)) for y in ys]
            r_p, r_s = pearson(xs, ys), spearman(xs, ys)
            if r_p is None:
                continue
            out.append({"x": k1, "y": k2, "n": len(common),
                        "pearson": round(r_p, 3),
                        "spearman": round(r_s, 3) if r_s is not None else None})
    out.sort(key=lambda d: -abs(d["pearson"]))
    return out


def size_regression(conn, outcome: str = "pses_psych_healthy_pct") -> dict | None:
    panel = latest_panel(conn, [outcome, "headcount"])
    rows = [(v[outcome], math.log10(max(v["headcount"], 1)))
            for v in panel.values() if outcome in v and "headcount" in v]
    if len(rows) < 8:
        return None
    y = [r[0] for r in rows]
    X = [[r[1]] for r in rows]
    fit = ols(y, X)
    if fit:
        fit["outcome"] = outcome
        fit["predictors"] = ["log10_headcount"]
    return fit


def compute_all(conn) -> dict:
    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "league_tables": {}, "movers": {}, "correlations": correlation_screen(conn),
        "regressions": [], "service_wide": [],
    }
    for key in ("pses_psych_healthy_pct", "pses_high_stress_pct",
                "pses_harassment_pct", "pses_emotional_exhaustion_pct"):
        table = league_table(conn, key)
        if table["n"]:
            result["league_tables"][key] = table
        mv = movers(conn, key, "2022", "2024")
        if mv:
            result["movers"][key] = mv
    for outcome in ("pses_psych_healthy_pct", "pses_high_stress_pct"):
        fit = size_regression(conn, outcome)
        if fit:
            result["regressions"].append(fit)
    result["service_wide"] = [dict(r) for r in conn.execute(
        "SELECT metric_key, period, value, unit, quote, source_name, url "
        "FROM v_service_wide ORDER BY metric_key, period").fetchall()]
    return result


def stats_for_insight(conn) -> str:
    """Compact text bundle handed to the insight agent (its ONLY evidence)."""
    stats = compute_all(conn)
    lines = ["PRE-COMPUTED STATISTICS (the only permissible evidence base):", ""]
    lines.append("== Service-wide anchors ==")
    for m in stats["service_wide"]:
        lines.append(f"- {m['metric_key']} [{m['period']}] = {m['value']} {m['unit']} "
                     f"(source: {m['source_name'] or m['url']})")
    for key, table in stats["league_tables"].items():
        lines.append(f"\n== League table: {key} (n={table['n']} agencies, latest period) ==")
        lines.append("lowest: " + "; ".join(
            f"{r['name_en']} {r['value']}" for r in table["lowest"][:5]))
        lines.append("highest: " + "; ".join(
            f"{r['name_en']} {r['value']}" for r in table["highest"][-5:]))
    for key, mv in stats["movers"].items():
        lines.append(f"\n== Movers 2022->2024: {key} ==")
        for d in mv[:5]:
            lines.append(f"- {d['agency_id']}: {d['from']} -> {d['to']} (Δ{d['delta']})")
        for d in mv[-5:]:
            lines.append(f"- {d['agency_id']}: {d['from']} -> {d['to']} (Δ{d['delta']})")
    if stats["correlations"]:
        lines.append("\n== Cross-agency correlations (latest period) ==")
        for c in stats["correlations"][:15]:
            lines.append(f"- {c['x']} vs {c['y']}: pearson={c['pearson']} "
                         f"spearman={c['spearman']} n={c['n']}")
    for fit in stats["regressions"]:
        coefs = ", ".join(f"{p}={round(c, 3)}" for p, c in
                          zip(fit["predictors"], fit["coefs"]))
        lines.append(f"\n== OLS: {fit['outcome']} ~ {'+'.join(fit['predictors'])} "
                     f"== n={fit['n']} R2={round(fit['r2'], 3) if fit['r2'] is not None else 'n/a'} "
                     f"{coefs} intercept={round(fit['intercept'], 2)}")
    return "\n".join(lines)


def render_report(conn, path=None) -> str:
    path = path or (config.REPORTS_DIR / "findings.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    stats = compute_all(conn)
    coverage = conn.execute(
        "SELECT COUNT(DISTINCT agency_id) FROM metrics WHERE agency_id IS NOT NULL "
        "AND status <> 'rejected'").fetchone()[0]
    eas = conn.execute("SELECT COUNT(*) FROM agencies WHERE eas_client = 1").fetchone()[0]

    out = ["# Federal Health Claims — Findings", "",
           f"_Generated {stats['generated_at']}. Every figure carries provenance "
           f"in the database (`metrics` → `documents` → `sources`)._", "",
           f"- Agencies with at least one metric: **{coverage}**",
           f"- Confirmed Health Canada EAS clients: **{eas}**", "",
           "## Service-wide claims picture", ""]
    for m in stats["service_wide"]:
        out.append(f"- **{m['metric_key']}** [{m['period']}]: {m['value']:g} {m['unit']} — "
                   f"\"{(m['quote'] or '')[:140]}\" ([source]({m['url']}))")
    for key, table in stats["league_tables"].items():
        out += ["", f"## League table — `{key}` (n={table['n']})", "",
                "| Rank | Agency | Period | Value |", "|---|---|---|---|"]
        ranked = table["lowest"] + [r for r in table["highest"]
                                    if r not in table["lowest"]]
        for i, r in enumerate(ranked, 1):
            out.append(f"| {i} | {r['name_en']} | {r['period']} | {r['value']:g} |")
    if stats["correlations"]:
        out += ["", "## Cross-agency correlation screen", "",
                "| x | y | n | Pearson | Spearman |", "|---|---|---|---|---|"]
        for c in stats["correlations"][:15]:
            out.append(f"| {c['x']} | {c['y']} | {c['n']} | {c['pearson']} | {c['spearman']} |")
        out.append("")
        out.append("_Association ≠ causation; organization-level averages carry "
                   "ecological-fallacy risk._")
    insights = conn.execute(
        "SELECT title, statement, confidence, status, skeptic_note FROM insights "
        "ORDER BY CASE status WHEN 'confirmed' THEN 0 ELSE 1 END, insight_id").fetchall()
    if insights:
        out += ["", "## Insights (skeptic-reviewed)", ""]
        for i in insights:
            badge = "✅" if i["status"] == "confirmed" else "⚠️"
            out.append(f"### {badge} {i['title']} _[{i['confidence']}, {i['status']}]_")
            out.append(i["statement"])
            if i["skeptic_note"]:
                out.append(f"> Skeptic: {i['skeptic_note']}")
            out.append("")
    out += ["", "## Method & caveats", "",
            "Aggregate public data only; per-agency claims series (EAP utilization, "
            "GECA) require ATIP and are integrated as they arrive. PSES is a survey "
            "(response-rate bias applies); claims aggregates reflect plan design "
            "changes as well as underlying health. See RESEARCH_PLAN.md."]
    text = "\n".join(out)
    path.write_text(text, encoding="utf-8")
    return str(path)
