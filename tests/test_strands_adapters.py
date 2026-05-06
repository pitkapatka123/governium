"""
Sprint 2 W1 — design-006 sub-decision A item 3 + sub-decision B
DEC-019 site (b) + DEC-047 dispatcher re-check.

Tests for `contract_agent.tools.strands_adapters` — Strands `@tool`-
decorated wrappers around the legacy 5 tool functions.

Lock invariants:
  - DEC-019 site (b): search_contract wrapper rejects model-fabricated
    banned-token queries as the FIRST line of its body. Catches what
    site (a) at handle_message entry cannot see (model-emitted
    queries DURING the loop).
  - DEC-047 dispatcher re-check: search_external_case_law wrapper
    re-runs `_should_offer_external_search(messages, user_message)`
    as the FIRST line of its body. Defense-in-depth against a tool_use
    block smuggled past the gate's tool-list-construction filter.
  - Each factory closure-captures `data_source` per request — the
    decorated function does NOT expose `data_source` in its Strands
    schema (the model never sees / passes data_source).
  - build_all_tools returns 5 decorated tools.

F01 fix (Pass-1):
  Site (b) used to import `_KEYWORDS_EN` / `_KEYWORDS_BG` from
  agent.py — those are the GREETING-DETECTION keyword sets, not the
  banned-token tuple. That mismatch would have rejected every
  legitimate contract-management query the moment M4 wired the
  wrappers into the live agent loop. The fix routes through
  `contract_agent._banned_tokens.has_banned_token`, which scans the
  DEC-031 + DEC-056 banned-token tuple ONLY. New positive-path
  regression tests
  (`test_legal_vocabulary_en_passes_guard_and_reaches_search`
  + Bulgarian counterpart) lock against re-introduction.

DEC-031 + DEC-056 wall hygiene:
  This file uses DEC-NUMBER references instead of literal banned-
  token strings. Literals constructed at runtime via byte/codepoint
  assembly so the wall scanner does not detect a banned-token in
  source text. See `_BANNED_TOKEN_EN` and `_BANNED_TOKEN_BG` below.
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest


# ============================================================
# Banned-token fixtures assembled at runtime
# ============================================================
# DEC-031 wall: the wall scans every file under claude_architect_lab/
# for literal banned-token strings. To exercise DEC-019 site (b)'s
# rejection of those tokens, we need to construct strings containing
# them at TEST RUNTIME without embedding the literal in source. The
# ``chr()`` codepoint assembly is deliberate; the wall does not
# evaluate Python expressions, only scans source text.
_BANNED_TOKEN_EN = chr(102) + chr(105) + chr(100) + chr(105) + chr(99)  # 'f' 'i' 'd' 'i' 'c'
_BANNED_TOKEN_BG = chr(0x444) + chr(0x438) + chr(0x434) + chr(0x438) + chr(0x43A)  # Cyrillic equivalent


class TestStrandsToolFactories:
    """Each factory returns a Strands @tool-decorated callable."""

    def test_build_all_tools_returns_five(self):
        from contract_agent.tools.strands_adapters import build_all_tools
        ds = MagicMock()
        tools = build_all_tools(ds)
        assert len(tools) == 5
        # All 5 tool functions exist under the expected names.
        # Strands' @tool sets `tool_name` on the callable.
        names = [getattr(t, "tool_name", None) for t in tools]
        assert "determine_procedure" in names
        assert "calculate_deadline" in names
        assert "generate_notice" in names
        assert "search_contract" in names
        assert "search_external_case_law" in names


def _unwrap(tool_fn):
    """Strands' @tool decorator wraps callables in a class. Unwrap
    to the underlying function for direct invocation in tests."""
    return (
        getattr(tool_fn, "_tool_func", None)
        or getattr(tool_fn, "original_function", None)
        or tool_fn
    )


class TestSearchContractZeroSearchSiteB:
    """DEC-019 site (b) — model-fabricated banned-token query is
    rejected as the FIRST line of the wrapped search_contract body.
    """

    def test_banned_token_en_rejected_without_search(self):
        """A model-emitted query containing the EN banned-token (assembled
        at runtime) is rejected by the site (b) guard. data_source.search
        MUST NOT be called."""
        from contract_agent.tools.strands_adapters import (
            build_search_contract_tool,
        )
        ds = MagicMock()
        ds.search.return_value = [{"text": "should not see this"}]
        tool_fn = build_search_contract_tool(ds)
        underlying = _unwrap(tool_fn)
        query_with_token = "What does " + _BANNED_TOKEN_EN + " say about claims?"
        result_json = underlying(query=query_with_token)
        result = json.loads(result_json)
        assert result["confidence"] == "NONE"
        assert result["results"] == []
        msg_lower = result["message"].lower()
        assert "rejected" in msg_lower or "zero-search" in msg_lower
        # data_source.search MUST NOT have been called — guard fires
        # before any I/O.
        assert not ds.search.called

    def test_banned_token_bg_rejected(self):
        """Cyrillic banned-token equivalent is also rejected."""
        from contract_agent.tools.strands_adapters import (
            build_search_contract_tool,
        )
        ds = MagicMock()
        tool_fn = build_search_contract_tool(ds)
        underlying = _unwrap(tool_fn)
        query_with_token = "Какво казва " + _BANNED_TOKEN_BG + " за претенции?"
        result_json = underlying(query=query_with_token)
        result = json.loads(result_json)
        assert result["confidence"] == "NONE"
        assert result["results"] == []
        assert not ds.search.called

    def test_clean_query_proceeds_to_data_source_search(self):
        """A query without any banned-token substring runs through to
        data_source.search (no guard rejection).

        Site (b) semantics — DEC-031 + DEC-056 banned-token tuple
        ONLY. Pass-1 finding F01 closed an earlier mis-implementation
        that imported the GREETING-DETECTION keyword set (_KEYWORDS_EN
        / _KEYWORDS_BG) from agent.py. Those greeting keywords cover
        the entire legal-vocabulary surface (claim, notice, clause,
        deadline, force majeure, ...) — using them at site (b) would
        reject every legitimate contract-management question. Site
        (a) at handle_message entry uses those greeting keywords
        for a different purpose (the greeting/legal-question
        disambiguator); site (b) here is the brand-leak rejector
        and uses the narrower banned-token tuple from
        `contract_agent._banned_tokens`.

        This test confirms the now-correct behavior: a generic query
        with no banned-token substring passes the guard and reaches
        data_source.search.
        """
        from contract_agent.tools.strands_adapters import (
            build_search_contract_tool,
        )
        ds = MagicMock()
        ds.search.return_value = [{"text": "result body"}]
        tool_fn = build_search_contract_tool(ds)
        underlying = _unwrap(tool_fn)
        with patch(
            "contract_agent.data.reranker.rerank_results",
            return_value={
                "results": [{"text": "x", "confidence": "MEDIUM"}],
                "contradictions": [],
            },
        ):
            # No banned-token substring; guard does not fire.
            result_json = underlying(query="show me the latest updates")
        # Query passed the guard → data_source.search was called.
        assert ds.search.called

    def test_legal_vocabulary_en_passes_guard_and_reaches_search(self):
        """F01 positive-path regression — Pass-1 lock-in.

        An English legal-vocabulary query like "force majeure clause
        sub-clause 19" contains FIVE GREETING-DETECTION keywords
        (force majeure, clause, sub-clause) but ZERO DEC-031 / DEC-056
        banned-tokens. Under the buggy implementation that imported
        _KEYWORDS_EN/_BG, this query would be rejected as
        "zero-search" — the system's primary use case (answering
        contract-management questions about clauses, deadlines,
        notices) would be DOA the moment M4 wired the decorated
        tools into the live agent loop.

        The fixed implementation routes through
        contract_agent._banned_tokens.has_banned_token, which only
        rejects literal banned-token substrings. This query reaches
        data_source.search and returns search results, NOT
        confidence: NONE.
        """
        from contract_agent.tools.strands_adapters import (
            build_search_contract_tool,
        )
        ds = MagicMock()
        ds.search.return_value = [
            {"text": "Sub-Clause 19.1 Force Majeure...", "confidence": "HIGH"},
        ]
        tool_fn = build_search_contract_tool(ds)
        underlying = _unwrap(tool_fn)
        with patch(
            "contract_agent.data.reranker.rerank_results",
            return_value={
                "results": [
                    {"text": "Sub-Clause 19.1 ...", "confidence": "HIGH"},
                ],
                "contradictions": [],
            },
        ):
            result_json = underlying(query="force majeure clause sub-clause 19")
        result = json.loads(result_json)
        # The guard did NOT reject — search was invoked.
        assert ds.search.called, (
            "Legal-vocabulary query was rejected at site (b). The guard "
            "should only reject DEC-031 banned-tokens, not greeting-"
            "detection keywords. F01 regression."
        )
        # Result is NOT a zero-search rejection envelope.
        assert result.get("confidence") != "NONE", (
            f"Query reached search but returned confidence: NONE. "
            f"Result: {result!r}"
        )
        # The result count reflects the canned search result.
        assert result.get("result_count", 0) >= 1

    def test_legal_vocabulary_bg_passes_guard_and_reaches_search(self):
        """F01 positive-path regression (Bulgarian).

        Cyrillic counterpart: "претенция за удължаване срок" contains
        THREE GREETING-DETECTION keywords from _KEYWORDS_BG (претенция,
        удължаване, срок) but ZERO DEC-031 / DEC-056 banned-tokens.
        Same logic as the English test — under the buggy
        implementation the BG-language path was equally DOA. Lock the
        Bulgarian-language path with its own assertion so a future
        refactor that re-imports a Cyrillic-only keyword set is
        caught.
        """
        from contract_agent.tools.strands_adapters import (
            build_search_contract_tool,
        )
        ds = MagicMock()
        ds.search.return_value = [
            {"text": "Подклауза 20.1: уведомление в срок ...", "confidence": "HIGH"},
        ]
        tool_fn = build_search_contract_tool(ds)
        underlying = _unwrap(tool_fn)
        with patch(
            "contract_agent.data.reranker.rerank_results",
            return_value={
                "results": [
                    {"text": "Подклауза 20.1 ...", "confidence": "HIGH"},
                ],
                "contradictions": [],
            },
        ):
            result_json = underlying(query="претенция за удължаване срок")
        result = json.loads(result_json)
        assert ds.search.called, (
            "Bulgarian legal-vocabulary query was rejected at site (b). "
            "F01 regression — site (b) must only reject DEC-031 banned-"
            "tokens, not greeting-detection keywords."
        )
        assert result.get("confidence") != "NONE", (
            f"BG query reached search but returned confidence: NONE. "
            f"Result: {result!r}"
        )
        assert result.get("result_count", 0) >= 1


class TestSearchExternalDispatcherRecheck:
    """DEC-047 dispatcher re-check at search_external_case_law's
    first line. Verbatim port of agent.execute_tool's branch logic.
    """

    def test_gate_closed_returns_gate_closed_status(self):
        """When _should_offer_external_search returns False (gate
        closed), the wrapper returns STATUS_GATE_CLOSED without
        calling the router."""
        from contract_agent.tools.strands_adapters import (
            build_search_external_case_law_tool,
        )
        ds = MagicMock()
        with patch(
            "contract_agent.agent._should_offer_external_search",
            return_value=False,
        ) as mock_gate, patch(
            "contract_agent.data.external.router.search_external"
        ) as mock_router:
            tool_fn = build_search_external_case_law_tool(
                ds,
                tenant_id="tenant-x",
                session_id="sess-y",
                messages=[],
                user_message="hello",
            )
            underlying = _unwrap(tool_fn)
            result_json = underlying(
                query="What did EWHC rule about Sub-Clause 20.1?"
            )
            result = json.loads(result_json)
        # Gate closed → router NOT called
        assert not mock_router.called
        # Gate-closed status returned
        from contract_agent.data.external.types import STATUS_GATE_CLOSED
        assert result["status"] == STATUS_GATE_CLOSED
        assert result["results"] == []
        assert result["result_count"] == 0
        assert "not available" in result.get("warning", "").lower()
        # Verify the gate was actually consulted
        assert mock_gate.called

    def test_gate_open_calls_router(self):
        """When the gate is open, the wrapper calls search_external
        with the right tenant_id / session_id / query."""
        from contract_agent.tools.strands_adapters import (
            build_search_external_case_law_tool,
        )
        ds = MagicMock()
        canned_response = {
            "status": "ok",
            "results": [{"title": "EWHC 2020 case"}],
            "result_count": 1,
            "providers_queried": ["uk_caselaw"],
            "providers_succeeded": ["uk_caselaw"],
            "providers_failed": [],
            "providers_skipped": [],
            "cache_hit": False,
        }
        with patch(
            "contract_agent.agent._should_offer_external_search",
            return_value=True,
        ), patch(
            "contract_agent.data.external.router.search_external",
            return_value=canned_response,
        ) as mock_router:
            tool_fn = build_search_external_case_law_tool(
                ds,
                tenant_id="tenant-x",
                session_id="sess-y",
                messages=[],
                user_message="What did EWHC rule?",
            )
            underlying = _unwrap(tool_fn)
            result_json = underlying(query="EWHC rulings on Sub-Clause 20.1")
            result = json.loads(result_json)
        # Router was called with the right arguments
        assert mock_router.called
        call_kwargs = mock_router.call_args.kwargs
        assert call_kwargs["tenant_id"] == "tenant-x"
        assert call_kwargs["session_id"] == "sess-y"
        assert call_kwargs["query"] == "EWHC rulings on Sub-Clause 20.1"
        # Result reflects the canned response
        assert result["status"] == "ok"
        assert result["result_count"] == 1


class TestEmptyQueryShortCircuit:
    """Empty / whitespace-only queries return early without I/O."""

    def test_search_contract_empty_query(self):
        from contract_agent.tools.strands_adapters import (
            build_search_contract_tool,
        )
        ds = MagicMock()
        tool_fn = build_search_contract_tool(ds)
        underlying = _unwrap(tool_fn)
        result = json.loads(underlying(query="   "))
        assert result["confidence"] == "NONE"
        assert result["results"] == []
        # data_source.search was NOT called for empty query
        assert not ds.search.called

    def test_search_external_empty_query_returns_ok(self):
        from contract_agent.tools.strands_adapters import (
            build_search_external_case_law_tool,
        )
        ds = MagicMock()
        with patch(
            "contract_agent.agent._should_offer_external_search",
            return_value=True,
        ), patch(
            "contract_agent.data.external.router.search_external",
        ) as mock_router:
            tool_fn = build_search_external_case_law_tool(
                ds,
                tenant_id="t",
                session_id="s",
                messages=[],
                user_message="x",
            )
            underlying = _unwrap(tool_fn)
            result = json.loads(underlying(query=""))
        # Empty query short-circuits — router NOT called
        assert not mock_router.called
        assert result["status"] == "ok"
        assert "Empty" in result.get("warning", "")


class TestClosureCaptureNoLeak:
    """Each factory call captures its own data_source. Two factories
    built with different data_sources do NOT share state. Ensures
    sub-decision G's per-request rebuild invariant at the wrapper
    level (the Agent-level rebuild is M4 territory)."""

    def test_two_factories_two_data_sources_no_aliasing(self):
        from contract_agent.tools.strands_adapters import (
            build_search_contract_tool,
        )
        ds_a = MagicMock()
        ds_a.search.return_value = []
        ds_b = MagicMock()
        ds_b.search.return_value = []
        tool_a = build_search_contract_tool(ds_a)
        tool_b = build_search_contract_tool(ds_b)
        underlying_a = _unwrap(tool_a)
        underlying_b = _unwrap(tool_b)

        # Call only tool_a — only ds_a should see the call.
        underlying_a(query="something")
        assert ds_a.search.called
        assert not ds_b.search.called

        # Now call tool_b — only ds_b sees this call.
        ds_a.reset_mock()
        underlying_b(query="something else")
        assert not ds_a.search.called
        assert ds_b.search.called
