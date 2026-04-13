"""
Shared types for the external case-law search layer.

Kept deliberately small and dependency-free so that the ABC
(base.py) and the concrete providers can import from here without
dragging in urllib3, xml parsing, or any provider-specific code.

ExternalResult is the normalized shape every provider returns. The
router then concatenates, reranks, truncates, and wraps the list
inside a structured tool response for the agent.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any


@dataclass
class ExternalResult:
    """
    A single result from an external public legal database.

    Providers return a list of these. The router merges across
    providers, applies the 10KB per-provider budget, the 2KB per-
    snippet budget, and reranks to top-5 before handing the merged
    list back to the agent.

    Fields:
        provider: canonical provider name (matches the provider's
            module filename without the ``.py``). Example:
            "uk_caselaw", "eurlex", "uk_legislation", "unctad",
            "worldbank".
        title: display title of the case / legislation / document.
        citation: formal citation string (e.g. "[2014] EWHC 1028 (TCC)").
            Empty string if the provider does not produce citations
            (e.g. UNCTAD treaty documents).
        url: canonical public URL where the full document lives.
            MUST be an HTTPS URL inside the provider's allowlist
            (DEC-041).
        snippet: short excerpt relevant to the query. Capped to 2KB
            by the router before injection into the LLM context.
        date: ISO date string (YYYY-MM-DD) when known, otherwise
            empty string. Year-only values are stored as YYYY-01-01.
        jurisdiction: free-form jurisdiction tag (e.g. "UK",
            "EU", "International"). Used by the agent to contextualise
            the citation.
        raw: optional provider-specific payload for debugging / future
            reranking. The router does NOT send this to the LLM.
    """

    provider: str
    title: str
    citation: str
    url: str
    snippet: str
    date: str = ""
    jurisdiction: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def to_public_dict(self) -> dict[str, Any]:
        """Return the LLM-facing subset (everything except ``raw``).

        The ``raw`` field may contain provider-specific schema that is
        not useful for the model and may inflate token cost. The router
        calls this before serialising results for Bedrock injection.
        """
        d = asdict(self)
        d.pop("raw", None)
        return d


# ============================================================
# Structured tool response shape (what search_external_case_law
# returns to the agent). Keeping this documented in one place so
# the router, the escalation gate, and the system prompt YAML can
# all agree on the same contract.
# ============================================================

# Status values for the tool response "status" field.
STATUS_OK = "ok"
STATUS_CACHE_HIT = "cache_hit"
STATUS_ALL_PROVIDERS_FAILED = "all_providers_failed"
STATUS_BUDGET_EXHAUSTED = "budget_exhausted"
STATUS_DISABLED = "disabled"
STATUS_NOT_OPTED_IN = "not_opted_in"
# P0-2 audit fix: dispatcher-level gate rejection. Returned by
# agent.execute_tool when the 5-condition escalation gate is closed
# for the current turn but the model emits a tool_use block for
# search_external_case_law anyway (e.g. via prompt injection
# smuggling a fake tool invocation into the messages history). The
# router is NEVER called on this path — the dispatcher short-circuits
# and the LLM is instructed via the system prompt to NOT retry.
STATUS_GATE_CLOSED = "gate_closed"
