"""
Sprint 2 W1 — design-006 sub-decision A item 3 (M3 commit).

Strands `@tool` decorator wrappers for the existing 5 tool functions
(determine_procedure, calculate_deadline, generate_notice,
search_contract, search_external_case_law). The decorated copies
COEXIST with the legacy `agent.execute_tool` dispatcher in this
commit; they are untested in the runtime path until M4 wires them
in via `_load_decorated_tools(data_source)`.

Closure-capture per design-006 sub-decision G:
  Each `build_*_tool(data_source, ...)` factory returns a fresh
  Strands `@tool`-decorated function with `data_source` (and
  request-scoped tenant_id / session_id / user_message / messages
  for the search tools) closure-captured. The Agent rebuilt per
  request (sub-decision D) creates fresh closures per invocation;
  no module-level tenant state.

Defense-in-depth invariants preserved verbatim from agent.py:
  - DEC-019 site (b): `_zero_search_block(query)` runs as the FIRST
    line of `search_contract`'s wrapped body. Catches model-
    fabricated banned-token queries that the user-message-level
    site (a) cannot see.
  - DEC-047 dispatcher re-check: `_should_offer_external_search`
    fires as the FIRST line of `search_external_case_law`'s wrapped
    body. Catches a tool_use block that smuggled past the gate's
    tool-list-construction filter.
  - DEC-022 search cap is enforced at tool-list-build time in agent.py
    (NOT here — the cap drops the tool from the next turn's tool list,
    not from execution). The wrappers do not re-enforce the cap.
  - DEC-051 external cap mirrors the same shape.

These wrappers do NOT replace the agent.py dispatchers. M4 will
delete agent.execute_tool / agent._run_tool_loop and route through
the Strands Agent loop with these wrappers as the live tool registry.
For now, both paths exist — see test_lazy_imports.py for what the
import surface looks like.
"""
from __future__ import annotations

import json
import logging
from typing import Callable

from strands import tool

from contract_agent._banned_tokens import has_banned_token

logger = logging.getLogger(__name__)


# ============================================================
# DEC-019 zero-search keyword block — site (b)
# ============================================================
# This is the model-fabricated-tool-input guard. The user-message
# guard (site (a)) lives in agent.py::_KEYWORDS_EN /_KEYWORDS_BG
# and runs at handle_message entry — site (a)'s job is the
# greeting/legal-question disambiguator, NOT the brand-leak
# rejector.
#
# Site (b) MUST use the DEC-031 + DEC-056 banned-token vocabulary,
# NOT the greeting-detection vocabulary from agent.py. Earlier
# spike code imported `_KEYWORDS_EN`/`_KEYWORDS_BG` here — that is
# the GREETING-DETECTION set (claim, notice, clause, deadline, ...
# extension-of-time, force-majeure, ...) which is dramatically
# broader than the banned-token tuple. Using it as the site (b)
# guard would reject every legitimate contract-question query
# (e.g., "force majeure clause", "претенция за удължаване срок")
# with a "zero-search" message even though the user is asking
# exactly the kind of legal question the system is designed to
# answer. That mismatch was Pass-1 finding F01; the fix routes
# through `contract_agent._banned_tokens.has_banned_token`, which
# scans for the DEC-031 + DEC-056 banned-token set ONLY.
#
# Single source of truth — `contract_agent._banned_tokens` is the
# canonical home for the tuple. The brand-regression wall test
# (under `tests/`) imports the same tuple, keeping wall + runtime
# guard in lockstep.


def _has_zero_search_keyword(query: str) -> bool:
    """Return True if the query string contains any DEC-031 / DEC-056
    banned-token substring that triggers the DEC-019 zero-search hard
    block at site (b).

    The vocabulary is the canonical banned-token tuple in
    `contract_agent._banned_tokens` — NOT the greeting-detection
    keyword sets in `agent.py` (a confusion that Pass-1 finding F01
    closed). The legal vocabulary used by contract-management
    queries ("clause", "deadline", "force majeure", "претенция",
    "срок", ...) is specifically expected to PASS this guard so the
    search actually fires.
    """
    return has_banned_token(query)


# ============================================================
# Strands tool factories — closure-capture data_source per request
# ============================================================
# Each `build_*_tool(...)` returns a fresh `@tool`-decorated function.
# Per design-006 sub-decision G, the Agent is rebuilt per request,
# so each handle_message invocation calls these factories once with
# its own data_source. No module-level tenant state.
#
# Why factories instead of just decorating the underlying functions:
# Strands' @tool decorator extracts the function signature for the
# JSON schema. The underlying tool functions take a `data_source`
# argument; we don't want the model to pass that — it must be
# closure-captured at agent-construction time. Wrapping in a closure
# hides `data_source` from Strands' signature inspection.


def build_determine_procedure_tool(
    data_source,
    project_context: str = "",
) -> Callable:
    """Return a Strands `@tool`-decorated determine_procedure
    function with `data_source` + `project_context` closure-captured.
    """
    from contract_agent.tools.orchestrator import determine_procedure as _impl

    @tool
    def determine_procedure(event_description: str, event_date: str) -> str:
        """Classify a construction-contract event into one or more
        event types (e.g. exceptional_event, variation_order,
        payment_overdue). Returns a classification handoff with
        event_types, reasoning, and an instruction telling you what
        to search for next. This tool does NOT return procedural
        chains, trigger clauses, or deadlines — those must come
        from search_contract over the client's ingested contract.
        Use ONLY for EVENT-type queries (something happened that
        requires contractual action), not for information questions.

        Args:
            event_description: Full event description.
            event_date: Event date YYYY-MM-DD.

        Returns:
            Classification JSON string.
        """
        return _impl(
            event_description, event_date, data_source,
            project_context=project_context,
        )

    return determine_procedure


def build_calculate_deadline_tool(data_source) -> Callable:
    """Return a Strands `@tool`-decorated calculate_deadline
    function with `data_source` closure-captured.
    """
    from contract_agent.tools.deadline import calculate_deadline as _impl

    @tool
    def calculate_deadline(event_date: str, clause: str) -> str:
        """Calculate exact deadline date and days remaining for a
        contractual notice, based on deadline data extracted from
        the client's ingested contract.

        Args:
            event_date: Event date YYYY-MM-DD.
            clause: Sub-clause number as written in the client's
                contract.

        Returns:
            Deadline calculation JSON string.
        """
        return _impl(event_date, clause, data_source)

    return calculate_deadline


def build_generate_notice_tool() -> Callable:
    """Return a Strands `@tool`-decorated generate_notice
    function. No closure-capture (notice generation is a pure
    function over the classification JSON).
    """
    from contract_agent.tools.notice import generate_notice as _impl

    @tool
    def generate_notice(classification: str) -> str:
        """Generate a bilingual contractual notice draft using
        information from the client's ingested contract. Pass the
        full classification as a JSON string.

        Args:
            classification: Full classification JSON string.

        Returns:
            Bilingual notice draft.
        """
        return _impl(classification)

    return generate_notice


def build_search_contract_tool(
    data_source,
    project_context: str = "",
) -> Callable:
    """Return a Strands `@tool`-decorated search_contract function
    with `data_source` + `project_context` closure-captured.

    DEC-019 site (b): `_has_zero_search_keyword` runs as the FIRST
    line of the wrapped body. A model-fabricated query containing
    any DEC-031 / DEC-056 banned-token is rejected without firing
    the search.
    """
    from contract_agent.data.reranker import rerank_results

    @tool
    def search_contract(query: str) -> str:
        """Search ingested contract and engineering documents. For
        QUESTION and CALCULATION queries, call this 4 times with
        different query formulations before answering. Each search
        must use a DIFFERENT query — do not repeat the same words.

        Args:
            query: What to search for — describe the topic, not the
                clause number.

        Returns:
            Search results JSON with ranked passages, confidence
            label, and any contradictions.
        """
        # DEC-019 site (b) — model-fabricated banned-token guard.
        # User-message-level site (a) lives in agent.py and cannot
        # see queries the model fabricates DURING the loop.
        if _has_zero_search_keyword(query):
            logger.warning(
                "DEC-019 site (b): rejected model-fabricated "
                "banned-token query: %.100s",
                query,
            )
            return json.dumps({
                "results": [],
                "confidence": "NONE",
                "message": (
                    "Query rejected by zero-search keyword guard. "
                    "Reformulate without contract-standard branding "
                    "tokens."
                ),
            })

        query_clean = (query or "").strip()
        if not query_clean:
            return json.dumps({
                "results": [],
                "confidence": "NONE",
                "message": "Empty query.",
            })

        results = data_source.search(query_clean, top_k=5)
        if not results:
            return json.dumps({
                "results": [],
                "confidence": "NONE",
                "message": "No documents found.",
            })

        reranked = rerank_results(
            query_clean, results, project_context=project_context,
        )
        verified_results = reranked["results"]
        contradictions = reranked["contradictions"]

        overall_confidence = (
            verified_results[0].get("confidence", "NONE")
            if verified_results else "NONE"
        )
        response_data = {
            "results": verified_results,
            "confidence": overall_confidence,
            "result_count": len(verified_results),
        }
        if contradictions:
            response_data["contradictions"] = contradictions
            response_data["warning"] = (
                "CONTRADICTIONS DETECTED between search results. "
                "Verify before answering."
            )
        return json.dumps(response_data, ensure_ascii=False, default=str)

    return search_contract


def build_search_external_case_law_tool(
    data_source,
    *,
    tenant_id: str = "",
    session_id: str = "",
    messages: list | None = None,
    user_message: str = "",
) -> Callable:
    """Return a Strands `@tool`-decorated search_external_case_law
    function with the request-scoped tenant_id / session_id /
    messages / user_message closure-captured.

    DEC-047 dispatcher re-check: `_should_offer_external_search`
    fires as the FIRST line of the wrapped body. The 5-condition
    gate is also enforced at tool-list construction time in
    agent.py (M4 will preserve that enforcement). This re-check
    is the defense-in-depth dispatcher guard against a tool_use
    block that smuggled past the filter.
    """
    @tool
    def search_external_case_law(query: str) -> str:
        """Search public legal databases for construction-contract
        case law, international engineering precedent, and tribunal
        awards. Covers UK courts (EWHC, EWCA, UKSC), EU legislation
        and CJEU decisions, UK legislation, and international
        investment arbitration (ICSID, UNCITRAL). ONLY use this tool
        when the client's own ingested contract does not answer the
        question and the question is about case law or precedent
        rather than the client's specific contract. This tool is
        only available on the current turn when the system's
        escalation gate has decided it is needed — if it is not in
        your tool list, it is not available.

        Args:
            query: Case-law search query. Describe the legal issue
                in your own words; the system will translate to
                English and scrub PII before querying external
                databases.

        Returns:
            External search results JSON.
        """
        # DEC-047 dispatcher re-check. Verbatim port of the guard
        # in agent.execute_tool's search_external_case_law branch.
        from contract_agent.agent import _should_offer_external_search
        from contract_agent.data.external.types import STATUS_GATE_CLOSED
        if not _should_offer_external_search(messages or [], user_message or ""):
            logger.warning(
                "search_external_case_law invoked but escalation "
                "gate is closed (possible prompt-injection "
                "smuggling). Rejecting without calling the router."
            )
            return json.dumps({
                "status": STATUS_GATE_CLOSED,
                "query_en": query or "",
                "results": [],
                "result_count": 0,
                "providers_queried": [],
                "providers_succeeded": [],
                "providers_failed": [],
                "providers_skipped": [],
                "cache_hit": False,
                "warning": (
                    "External case-law search is not available for "
                    "this turn. Do not retry."
                ),
            }, ensure_ascii=False)

        query_clean = (query or "").strip()
        if not query_clean:
            return json.dumps({
                "status": "ok",
                "results": [],
                "result_count": 0,
                "providers_queried": [],
                "providers_succeeded": [],
                "providers_failed": [],
                "providers_skipped": [],
                "cache_hit": False,
                "warning": "Empty external search query — nothing to do.",
            })

        # DEC-053 lazy import — preserve cold-start budget.
        from contract_agent.data.external.router import search_external
        response_data = search_external(
            tenant_id=tenant_id or "",
            query=query_clean,
            session_id=session_id or "",
        )
        return json.dumps(response_data, ensure_ascii=False, default=str)

    return search_external_case_law


# ============================================================
# Convenience: build_all_tools — assemble the full tool list
# ============================================================
# Used by `_load_decorated_tools(data_source)` in M4. For now this
# is a callable utility but not invoked from the runtime path.


def build_all_tools(
    data_source,
    *,
    project_context: str = "",
    tenant_id: str = "",
    session_id: str = "",
    messages: list | None = None,
    user_message: str = "",
) -> list[Callable]:
    """Return the full list of Strands `@tool`-decorated functions
    for one request. Caller (M4 `_load_decorated_tools`) constructs
    once per request with the request-scoped data_source and
    tenant_id / session_id / messages / user_message captured.

    Tool-filtering decisions (DEC-022 search cap, DEC-047
    escalation gate, DEC-051 external cap) happen OUTSIDE this
    function — at the agent-loop level when the next turn's tool
    list is built. This factory just returns ALL decorated tools
    so the loop can pick a subset.
    """
    return [
        build_determine_procedure_tool(data_source, project_context=project_context),
        build_calculate_deadline_tool(data_source),
        build_generate_notice_tool(),
        build_search_contract_tool(data_source, project_context=project_context),
        build_search_external_case_law_tool(
            data_source,
            tenant_id=tenant_id,
            session_id=session_id,
            messages=messages,
            user_message=user_message,
        ),
    ]
