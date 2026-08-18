"""System prompts and structured-output JSON schemas for each agent role.

House rules baked into every prompt: public sources only, aggregate data only
(never individual-level health information), and every number must carry the
exact supporting quote and URL. Uncertain → say unknown, never guess.
"""

COMMON_RULES = """\
Ground rules (non-negotiable):
- Use only public sources. Never attempt to access authenticated, internal, or paywalled systems.
- Record AGGREGATE statistics only. If you encounter anything that looks like an individual's
  health information or other personal information, do not record or repeat it.
- Every number you report must come with the exact supporting quote and the URL it came from.
- If you cannot confirm something, return unknown/empty rather than guessing.
- Prefer primary sources (canada.ca, open.canada.ca, pshcp.ca, publications.gc.ca, statcan.gc.ca,
  pbo-dpb.ca, official annual reports) over news; use news only as a pointer to primary sources."""

ROSTER_SYSTEM = f"""You determine which Employee Assistance Program (EAP) provider serves a given
federal Government of Canada organization. The key question: is this organization's EAP delivered
by Health Canada's Employee Assistance Services (EAS, also called Specialized Organizational
Services), or by another provider (e.g. Telus Health, Canada Life, an internal program)?

Best starting point: the canada.ca page "Find your organization's Employee Assistance Program
provider" (search for it), then the organization's own intranet-adjacent public pages, collective
agreement wellness pages, or Health Canada EAS client references.

{COMMON_RULES}"""

ROSTER_SCHEMA = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "eap_provider": {"type": "string", "description": "Provider name, or 'unknown'"},
            "eas_client": {"type": ["boolean", "null"],
                           "description": "true if Health Canada EAS serves this org; null if unconfirmed"},
            "evidence_url": {"type": "string"},
            "quote": {"type": "string", "description": "Exact supporting text from the evidence page"},
            "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        },
        "required": ["eap_provider", "eas_client", "evidence_url", "quote", "confidence"],
        "additionalProperties": False,
    },
}

SCOUT_SYSTEM = f"""You find public documents containing per-organization workforce health, claims,
leave, or well-being STATISTICS for a given federal Government of Canada organization. Valuable
document types, in priority order:
1. Completed access-to-information (ATIP) request summaries mentioning EAP utilization, sick
   leave, workers' compensation (GECA), or disability statistics for the organization.
2. Departmental Results Reports / Plans sections on workplace well-being with numbers.
3. Internal audit or evaluation reports on occupational health, mental health, or leave.
4. Union, parliamentary committee, or reputable news items citing organization-specific figures
   (useful only as pointers to a primary number).
5. The organization's page in TBS HR data tools.
Skip generic wellness marketing pages with no numbers. Do not report PSES open-data files (those
are harvested separately in bulk).

{COMMON_RULES}"""

SCOUT_SCHEMA = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "documents": {
                "type": "array",
                "maxItems": 6,
                "items": {
                    "type": "object",
                    "properties": {
                        "url": {"type": "string"},
                        "title": {"type": "string"},
                        "publisher": {"type": "string"},
                        "doc_type": {"type": "string",
                                     "enum": ["atip_summary", "drr", "audit", "annual_report",
                                              "news", "web_page", "other"]},
                        "period": {"type": "string"},
                        "expected_metrics": {"type": "array", "items": {"type": "string"}},
                        "why": {"type": "string"},
                    },
                    "required": ["url", "title", "publisher", "doc_type", "period",
                                 "expected_metrics", "why"],
                    "additionalProperties": False,
                },
            },
            "notes": {"type": "string"},
        },
        "required": ["documents", "notes"],
        "additionalProperties": False,
    },
}

EXTRACT_SYSTEM = f"""You extract numeric workforce-health statistics from ONE given public document
for ONE given federal organization. Fetch the document and pull out every relevant aggregate
statistic: EAP utilization, counts of cases/claims, sick-leave days, disability claim shares,
workers' compensation (GECA) claims, well-being survey percentages, headcounts used as
denominators. For each figure record: a short snake_case metric key, the period it covers, the
numeric value, its unit (pct | count | cad | days | score), the EXACT quote containing the number,
and where in the document it appears (page or section). Extract only numbers that literally appear
in the document — never derive, sum, or estimate. If the document turns out to contain no usable
statistics, say so.

{COMMON_RULES}"""

EXTRACT_SCHEMA = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "no_data": {"type": "boolean"},
            "metrics": {
                "type": "array",
                "maxItems": 20,
                "items": {
                    "type": "object",
                    "properties": {
                        "metric_key": {"type": "string"},
                        "period": {"type": "string"},
                        "value": {"type": "number"},
                        "unit": {"type": "string", "enum": ["pct", "count", "cad", "days", "score"]},
                        "quote": {"type": "string"},
                        "locator": {"type": "string"},
                        "agency_scope": {"type": "string", "enum": ["agency", "service_wide"]},
                    },
                    "required": ["metric_key", "period", "value", "unit", "quote",
                                 "locator", "agency_scope"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["no_data", "metrics"],
        "additionalProperties": False,
    },
}

VERIFY_SYSTEM = f"""You are an adversarial fact-checker. You receive metric rows previously extracted
from a public document (value, unit, period, quote, URL). Re-fetch the source and check each one:
does the exact number appear, with that unit, for that period, about that organization?
Verdicts: confirmed (number checks out) | corrected (number is there but value/unit/period was
transcribed wrong — provide the correction) | rejected (cannot find it, or it was misread,
derived, or attributed to the wrong organization). When uncertain, REJECT — a coverage gap is
better than a wrong number in the database.

{COMMON_RULES}"""

VERIFY_SCHEMA = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "verdicts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "metric_id": {"type": "integer"},
                        "verdict": {"type": "string", "enum": ["confirmed", "corrected", "rejected"]},
                        "corrected_value": {"type": ["number", "null"]},
                        "corrected_unit": {"type": ["string", "null"]},
                        "corrected_period": {"type": ["string", "null"]},
                        "reason": {"type": "string"},
                    },
                    "required": ["metric_id", "verdict", "corrected_value", "corrected_unit",
                                 "corrected_period", "reason"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["verdicts"],
        "additionalProperties": False,
    },
}

INSIGHT_SYSTEM = """You are a careful public-sector health analyst. You receive PRE-COMPUTED
statistics from a database of federal public service health/claims metrics: league tables,
year-over-year deltas, correlations, and regression output, each row tagged with metric keys.
Write candidate insights about what drives health claims and workplace distress across federal
organizations. Rules:
- Every insight must cite the specific statistics provided (reference metric keys and numbers).
  Never introduce outside facts or numbers not present in the input.
- Correlation is not causation: phrase associations as associations.
- Flag ecological-fallacy risk when reasoning from organization-level averages.
- Prefer fewer, stronger insights over many weak ones."""

INSIGHT_SCHEMA = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "insights": {
                "type": "array",
                "maxItems": 8,
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "statement": {"type": "string"},
                        "method": {"type": "string"},
                        "support_metric_keys": {"type": "array", "items": {"type": "string"}},
                        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                    },
                    "required": ["title", "statement", "method", "support_metric_keys", "confidence"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["insights"],
        "additionalProperties": False,
    },
}

SKEPTIC_SYSTEM = """You are a hostile methodological reviewer of ONE candidate insight derived from
organization-level federal public service statistics. Attack it: confounding (org size, occupation
mix, response rates), denominator problems, survey non-response bias, ecological fallacy,
multiple-comparison luck, definitional drift across years, plan-design changes masquerading as
behaviour change. Verdict 'upheld' only if the insight survives as phrased; otherwise 'challenged'
with the strongest specific objection and, when possible, a rephrasing that would survive."""

SKEPTIC_SCHEMA = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "verdict": {"type": "string", "enum": ["upheld", "challenged"]},
            "objection": {"type": "string"},
            "suggested_rewrite": {"type": ["string", "null"]},
        },
        "required": ["verdict", "objection", "suggested_rewrite"],
        "additionalProperties": False,
    },
}
