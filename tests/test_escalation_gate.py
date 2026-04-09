"""
Tests for the Phase C escalation gate in contract_agent/agent.py.

Covers DEC-047 (dynamic TOOL_DEFINITIONS filter), DEC-048
(confidence-driven), DEC-049 (bilingual keyword match), and DEC-051
(MAX_EXTERNAL_SEARCHES independence).

Run from project root:
    python -m pytest tests/test_escalation_gate.py -v
"""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from contract_agent.agent import (
    MAX_EXTERNAL_SEARCHES,
    TOOL_DEFINITIONS,
    _count_external_calls,
    _get_tools_for_call,
    _is_case_law_question,
    _max_confidence_seen,
    _should_offer_external_search,
)


def _assistant_search_block(tool_use_id: str = "tu1") -> dict:
    return {
        "role": "assistant",
        "content": [
            {
                "type": "tool_use",
                "id": tool_use_id,
                "name": "search_contract",
                "input": {"query": "something"},
            }
        ],
    }


def _tool_result(tool_use_id: str, confidence: str) -> dict:
    return {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": tool_use_id,
                "content": json.dumps({
                    "results": [{"text": "x", "confidence": confidence}],
                    "confidence": confidence,
                    "result_count": 1,
                }),
            }
        ],
    }


def _messages_with_n_searches(n: int, confidences: list[str] | None = None) -> list:
    """Build a messages list with n search_contract calls and matching
    tool_result blocks. ``confidences`` controls the per-result label
    and must have length >= n when supplied; defaults to all LOW."""
    if confidences is None:
        confidences = ["LOW"] * n
    messages: list = [{"role": "user", "content": "original question"}]
    for i in range(n):
        tu_id = f"tu{i}"
        messages.append(_assistant_search_block(tu_id))
        messages.append(_tool_result(tu_id, confidences[i]))
    return messages


# =============================================================
# DEC-049 — case-law question detection
# =============================================================


class TestIsCaseLawQuestion:
    """Bilingual keyword match. No LLM call."""

    @pytest.mark.parametrize("msg", [
        "What case law exists on time-bar under construction contracts?",
        "Has any tribunal ruled on this issue?",
        "Is there an EWHC judgment on point?",
        "Which ICSID award addresses this scenario?",
        "I need the precedent on dispute adjudication.",
        "Looking for an arbitration award.",
    ])
    def test_english_positives(self, msg):
        assert _is_case_law_question(msg) is True

    @pytest.mark.parametrize("msg", [
        "Има ли съдебна практика по този въпрос?",
        "Търся прецедент за удължаване на срок.",
        "Какво е решението на съда?",
        "Трябва ми арбитраж относно срока.",
    ])
    def test_bulgarian_positives(self, msg):
        assert _is_case_law_question(msg) is True

    @pytest.mark.parametrize("msg", [
        "What does sub-clause 20.1 of my contract say?",
        "Calculate the deadline for our notice.",
        "Hello",
        "Какъв е срокът за подаване на уведомление?",
    ])
    def test_non_case_law_queries_return_false(self, msg):
        assert _is_case_law_question(msg) is False

    def test_empty_string_returns_false(self):
        assert _is_case_law_question("") is False
        assert _is_case_law_question(None) is False


# =============================================================
# DEC-048 — max confidence seen
# =============================================================


class TestMaxConfidenceSeen:
    def test_no_searches_returns_none(self):
        assert _max_confidence_seen([]) == "NONE"

    def test_all_low_returns_low(self):
        messages = _messages_with_n_searches(2, ["LOW", "LOW"])
        assert _max_confidence_seen(messages) == "LOW"

    def test_mixed_returns_max(self):
        messages = _messages_with_n_searches(3, ["LOW", "HIGH", "NONE"])
        assert _max_confidence_seen(messages) == "HIGH"

    def test_none_and_low_returns_low(self):
        messages = _messages_with_n_searches(2, ["NONE", "LOW"])
        assert _max_confidence_seen(messages) == "LOW"


# =============================================================
# _count_external_calls
# =============================================================


class TestCountExternalCalls:
    def test_zero_when_no_external_calls(self):
        messages = _messages_with_n_searches(3)
        assert _count_external_calls(messages) == 0

    def test_counts_tool_use_blocks(self):
        messages = [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "name": "search_external_case_law", "id": "x1", "input": {"query": "a"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "x1", "content": "{}"}
            ]},
            {"role": "assistant", "content": [
                {"type": "tool_use", "name": "search_external_case_law", "id": "x2", "input": {"query": "b"}},
            ]},
        ]
        assert _count_external_calls(messages) == 2


# =============================================================
# DEC-047 — _should_offer_external_search matrix
# =============================================================


class TestShouldOfferExternalSearch:
    """The 5-condition gate — each condition tested in isolation and
    in combination."""

    def test_returns_false_with_no_searches(self):
        msgs = _messages_with_n_searches(0)
        assert _should_offer_external_search(
            msgs, "What case law applies?"
        ) is False

    def test_returns_false_with_one_search(self):
        msgs = _messages_with_n_searches(1, ["LOW"])
        assert _should_offer_external_search(
            msgs, "What case law applies?"
        ) is False

    def test_returns_false_with_high_confidence(self):
        msgs = _messages_with_n_searches(2, ["HIGH", "HIGH"])
        assert _should_offer_external_search(
            msgs, "What case law applies?"
        ) is False

    def test_returns_false_with_medium_confidence(self):
        msgs = _messages_with_n_searches(2, ["MEDIUM", "LOW"])
        assert _should_offer_external_search(
            msgs, "What case law applies?"
        ) is False

    def test_returns_false_without_case_law_keyword(self):
        msgs = _messages_with_n_searches(2, ["LOW", "LOW"])
        assert _should_offer_external_search(
            msgs, "What does sub-clause 20.1 say?"
        ) is False

    def test_returns_true_with_all_conditions_met(self):
        msgs = _messages_with_n_searches(2, ["LOW", "LOW"])
        assert _should_offer_external_search(
            msgs, "What case law exists on time-bar?"
        ) is True

    def test_master_killswitch_off_returns_false(self, monkeypatch):
        from contract_agent import config as cfg
        monkeypatch.setattr(cfg, "EXTERNAL_SEARCH_ENABLED", "false")
        msgs = _messages_with_n_searches(2, ["LOW", "LOW"])
        assert _should_offer_external_search(
            msgs, "What case law exists?"
        ) is False

    def test_all_providers_disabled_returns_false(self, monkeypatch):
        from contract_agent import config as cfg
        monkeypatch.setattr(cfg, "EXTERNAL_SEARCH_ENABLED", "true")
        monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_UK_CASELAW_ENABLED", "false")
        monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_EURLEX_ENABLED", "false")
        monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_UK_LEGISLATION_ENABLED", "false")
        monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_UNCTAD_ENABLED", "false")
        monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_WORLDBANK_ENABLED", "false")
        msgs = _messages_with_n_searches(2, ["LOW", "LOW"])
        assert _should_offer_external_search(
            msgs, "What case law exists?"
        ) is False


# =============================================================
# DEC-047 + DEC-051 — _get_tools_for_call filter
# =============================================================


class TestGetToolsForCall:
    def test_external_dropped_when_gate_closed(self):
        """Default empty messages → external dropped, 4 tools returned."""
        tools = _get_tools_for_call([{"role": "user", "content": "hi"}])
        names = {t["name"] for t in tools}
        assert "search_external_case_law" not in names
        assert len(tools) == 4

    def test_external_included_when_gate_opens(self):
        msgs = _messages_with_n_searches(2, ["LOW", "LOW"])
        tools = _get_tools_for_call(msgs, "What case law on time-bar?")
        names = {t["name"] for t in tools}
        assert "search_external_case_law" in names

    def test_external_dropped_after_cap(self):
        """DEC-051 — after MAX_EXTERNAL_SEARCHES external calls, the
        tool is dropped even if the gate would otherwise open it."""
        msgs = _messages_with_n_searches(2, ["LOW", "LOW"])
        # Add MAX_EXTERNAL_SEARCHES external tool_use blocks
        for i in range(MAX_EXTERNAL_SEARCHES):
            msgs.append({"role": "assistant", "content": [
                {"type": "tool_use", "name": "search_external_case_law",
                 "id": f"ex{i}", "input": {"query": "x"}},
            ]})
            msgs.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": f"ex{i}", "content": "{}"},
            ]})
        tools = _get_tools_for_call(msgs, "case law query")
        names = {t["name"] for t in tools}
        assert "search_external_case_law" not in names

    def test_internal_and_external_caps_independent(self):
        """Hitting MAX_SEARCHES does NOT drop the external tool when
        the gate is open, and vice versa."""
        # 2 internal searches with LOW confidence + case-law query
        msgs = _messages_with_n_searches(2, ["LOW", "LOW"])
        tools = _get_tools_for_call(msgs, "arbitration precedent")
        names = {t["name"] for t in tools}
        assert "search_contract" in names  # below cap
        assert "search_external_case_law" in names  # gate open
