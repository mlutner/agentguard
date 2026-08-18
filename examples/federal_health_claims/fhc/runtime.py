"""Guarded research-agent runtime.

Each research task is one Claude API conversation using server-side web search /
web fetch tools, executed as an async generator of AgentGuard step events and
consumed through @guard. Two budget layers:

1. AgentGuard's CostRegulator (token-estimate backstop) + LoopBreaker + Heartbeat
   + max_steps, via the step events we yield.
2. Precise USD accounting from `response.usage` at current model prices, enforced
   in this runtime and persisted per run in `agent_runs`.
"""

from __future__ import annotations

import json
from typing import Any

from . import config

# Models that accept the 2026-02-09 web tool variants and output_config.effort.
_MODERN_PREFIXES = (
    "claude-fable-5", "claude-opus-5", "claude-opus-4-8", "claude-opus-4-7",
    "claude-opus-4-6", "claude-sonnet-5", "claude-sonnet-4-6",
)
# Models where effort tops out at "high".
_EFFORT_HIGH_CAP_PREFIXES = ("claude-opus-4-6", "claude-sonnet-4-6")
# Models eligible for server-side refusal fallbacks by default.
_FALLBACK_PREFIXES = ("claude-fable-5", "claude-opus-5")

_fallbacks_available = True  # flipped off for the session on a 400


def _is_modern(model: str) -> bool:
    return model.startswith(_MODERN_PREFIXES)


def build_tools(model: str, max_searches: int, max_fetches: int) -> list[dict]:
    tools: list[dict] = []
    if max_searches > 0:
        tools.append({
            "type": "web_search_20260209" if _is_modern(model) else "web_search_20250305",
            "name": "web_search",
            "max_uses": max_searches,
        })
    if max_fetches > 0:
        tools.append({
            "type": "web_fetch_20260209" if _is_modern(model) else "web_fetch_20250910",
            "name": "web_fetch",
            "max_uses": max_fetches,
            "max_content_tokens": 60_000,
        })
    return tools


def _output_config(model: str, effort: str, schema: dict | None) -> dict | None:
    cfg: dict[str, Any] = {}
    if _is_modern(model):
        if model.startswith(_EFFORT_HIGH_CAP_PREFIXES) and effort in ("xhigh", "max"):
            effort = "high"
        cfg["effort"] = effort
    if schema is not None:
        cfg["format"] = schema
    return cfg or None


async def _create_message(client, *, model: str, system: str, messages: list,
                          tools: list, out_cfg: dict | None):
    """One Messages API call; uses server-side refusal fallbacks when eligible."""
    global _fallbacks_available
    import anthropic

    kwargs: dict[str, Any] = dict(
        model=model, max_tokens=16000, system=system, messages=messages,
    )
    if tools:
        kwargs["tools"] = tools
    if out_cfg:
        kwargs["output_config"] = out_cfg

    use_fallbacks = (
        config.FALLBACKS_ENABLED and _fallbacks_available
        and model.startswith(_FALLBACK_PREFIXES)
    )
    if use_fallbacks:
        try:
            return await client.beta.messages.create(
                betas=[config.FALLBACKS_BETA], fallbacks="default", **kwargs
            )
        except anthropic.BadRequestError:
            # Platform/org without the beta: degrade gracefully, once.
            _fallbacks_available = False
    return await client.messages.create(**kwargs)


async def research_steps(client, *, role: str, system: str, user: str,
                         schema: dict | None, run_stats: dict):
    """Async generator of AgentGuard step events for one research task.

    The final parsed JSON lands in run_stats["result"]; run_stats["outcome"]
    records how the run ended. Step granularity is one event per API turn
    (a single turn may bundle several server-side tool uses — see README
    "Dogfooding notes" for why we guard at turn level).
    """
    cfg = config.ROLE_CFG[role]
    model = run_stats.setdefault("model", config.MODEL)
    tools = build_tools(model, cfg["max_searches"], cfg["max_fetches"])
    out_cfg = _output_config(model, cfg["effort"], schema)

    messages: list[dict] = [{"role": "user", "content": user}]
    continuations = 0
    parse_retry_done = False

    while True:
        if run_stats.get("cost_usd", 0.0) >= cfg["max_cost"]:
            run_stats["outcome"] = "stop:precise_budget"
            return
        if run_stats.get("turns", 0) >= cfg["max_turns"] + 2 * cfg["max_turns"]:
            run_stats["outcome"] = "stop:max_turns"
            return

        try:
            resp = await _create_message(
                client, model=model, system=system, messages=messages,
                tools=tools, out_cfg=out_cfg,
            )
        except Exception as exc:  # surfaced per-run, never crashes the fan-out
            run_stats["outcome"] = f"error:{type(exc).__name__}"
            run_stats["notes"] = str(exc)[:300]
            return

        run_stats["turns"] = run_stats.get("turns", 0) + 1
        run_stats["input_tokens"] = run_stats.get("input_tokens", 0) + (resp.usage.input_tokens or 0)
        run_stats["output_tokens"] = run_stats.get("output_tokens", 0) + (resp.usage.output_tokens or 0)
        run_stats["cost_usd"] = run_stats.get("cost_usd", 0.0) + config.estimate_cost_usd(model, resp.usage)

        tool_uses = []
        for block in resp.content:
            if getattr(block, "type", "") == "server_tool_use":
                tool_uses.append({"tool": block.name,
                                  "input": json.loads(json.dumps(block.input, default=str, sort_keys=True))})
                if block.name == "web_search":
                    run_stats["searches"] = run_stats.get("searches", 0) + 1
                elif block.name == "web_fetch":
                    run_stats["fetches"] = run_stats.get("fetches", 0) + 1
        text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")

        # One AgentGuard step per API turn: LoopBreaker hashes tool+args, so
        # identical repeated turns (same searches re-issued) trip the breaker.
        yield {
            "type": "llm_turn",
            "tool": "llm_turn",
            "args": json.dumps(tool_uses, sort_keys=True) or f"turn:{run_stats['turns']}",
            "text": text,
        }

        if resp.stop_reason == "pause_turn":
            continuations += 1
            if continuations > 4:
                run_stats["outcome"] = "stop:pause_turn_limit"
                return
            messages = messages + [{"role": "assistant", "content": resp.content}]
            continue

        if resp.stop_reason == "refusal":
            run_stats["outcome"] = "refusal"
            details = getattr(resp, "stop_details", None)
            if details is not None:
                run_stats["notes"] = f"refusal:{getattr(details, 'category', None)}"
            return

        if schema is None:
            run_stats["result"] = {"text": text}
            run_stats["outcome"] = "completed"
            return

        try:
            run_stats["result"] = json.loads(text)
            run_stats["outcome"] = "completed"
            return
        except (json.JSONDecodeError, ValueError):
            if parse_retry_done:
                run_stats["outcome"] = "error:unparseable_json"
                run_stats["notes"] = text[:300]
                return
            parse_retry_done = True
            messages = messages + [
                {"role": "assistant", "content": resp.content},
                {"role": "user", "content": "Your last message was not valid JSON "
                                            "matching the required schema. Respond again "
                                            "with only the JSON object."},
            ]


async def run_guarded(client, *, role: str, system: str, user: str,
                      schema: dict | None) -> dict:
    """Run one research task under @guard; returns the run_stats dict.

    run_stats["result"] is the parsed JSON (or None if the run was stopped),
    run_stats["outcome"] is 'completed' | 'interrupt:<reason>' | 'stop:<...>' |
    'refusal' | 'error:<...>'.
    """
    from agentguard import guard

    cfg = config.ROLE_CFG[role]
    run_stats: dict[str, Any] = {"turns": 0, "searches": 0, "fetches": 0,
                                 "input_tokens": 0, "output_tokens": 0,
                                 "cost_usd": 0.0, "model": config.MODEL}

    guarded = guard(
        max_cost=cfg["max_cost"],
        max_steps=cfg["max_steps"],
        stall_timeout=cfg["stall_timeout"],
        model=config.MODEL,  # CostRegulator pricing lookup (falls back if unknown)
    )(lambda: research_steps(client, role=role, system=system, user=user,
                             schema=schema, run_stats=run_stats))

    async for step in guarded():
        step_type = step.get("type")
        if step_type in ("interrupt", "stop"):
            run_stats["outcome"] = f"{step_type}:{step.get('reason', 'unknown')}"
            run_stats.pop("result", None)  # a cut-off run's partial result is untrusted
            break

    run_stats.setdefault("outcome", "completed" if "result" in run_stats else "stop:no_output")
    run_stats.setdefault("result", None)
    return run_stats
