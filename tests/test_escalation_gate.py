"""
Tests for the Phase C escalation gate in contract_agent/agent.py.

Covers DEC-047 (dynamic TOOL_DEFINITIONS filter), DEC-048
(confidence-driven), DEC-062 (Sonnet LLM classification, supersedes
DEC-049 keyword match), and DEC-051 (MAX_EXTERNAL_SEARCHES
independence).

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
    _CASE_LAW_CLASSIFIER_SYSTEM,
    _classifier_cache,
    _count_external_calls,
    _get_tools_for_call,
    _is_case_law_question_llm,
    _max_confidence_seen,
    _should_offer_external_search,
)


@pytest.fixture(autouse=True)
def _clear_classifier_cache():
    """S02-AC: clear the per-turn classifier cache before each test so
    stale results from a previous test do not leak."""
    _classifier_cache.clear()
    yield
    _classifier_cache.clear()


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
# DEC-062 — case-law question detection (Sonnet classifier)
# =============================================================


def _mock_classifier_response(answer: str) -> dict:
    """Build a mock Bedrock/Anthropic response for the classifier."""
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "eu.anthropic.claude-sonnet-4-6",
        "content": [{"type": "text", "text": answer}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 50, "output_tokens": 1},
    }


class TestIsCaseLawQuestionLlm:
    """DEC-062: Sonnet classification for case-law questions."""

    @patch("contract_agent.agent.llm_client.invoke")
    def test_returns_true_when_classifier_says_yes(self, mock_invoke):
        mock_invoke.return_value = _mock_classifier_response("yes")
        assert _is_case_law_question_llm("What case law applies?") is True

    @patch("contract_agent.agent.llm_client.invoke")
    def test_returns_false_when_classifier_says_no(self, mock_invoke):
        mock_invoke.return_value = _mock_classifier_response("no")
        assert _is_case_law_question_llm("What does clause 20.1 say?") is False

    @patch("contract_agent.agent.llm_client.invoke")
    def test_yes_with_trailing_text_still_true(self, mock_invoke):
        """'Yes, this is about case law' starts with 'yes' -> True."""
        mock_invoke.return_value = _mock_classifier_response(
            "Yes, this is about case law"
        )
        assert _is_case_law_question_llm("tribunal ruling?") is True

    @patch("contract_agent.agent.llm_client.invoke")
    def test_timeout_returns_false_fail_closed(self, mock_invoke):
        mock_invoke.side_effect = TimeoutError("Bedrock timed out")
        assert _is_case_law_question_llm("case law query") is False

    @patch("contract_agent.agent.llm_client.invoke")
    def test_api_error_returns_false_fail_closed(self, mock_invoke):
        mock_invoke.side_effect = RuntimeError("Bedrock 500")
        assert _is_case_law_question_llm("precedent query") is False

    @patch("contract_agent.agent.llm_client.invoke")
    def test_system_prompt_contains_classifier_text(self, mock_invoke):
        """Verify the system prompt sent to Sonnet contains the expected
        classifier text."""
        mock_invoke.return_value = _mock_classifier_response("no")
        _is_case_law_question_llm("test message")
        kwargs = mock_invoke.call_args[1]
        assert kwargs["system"] == _CASE_LAW_CLASSIFIER_SYSTEM
        assert "external legal databases" in kwargs["system"]

    @patch("contract_agent.agent.llm_client.invoke")
    def test_only_user_message_sent_no_history(self, mock_invoke):
        """Verify only the user's latest message is sent, no history."""
        mock_invoke.return_value = _mock_classifier_response("no")
        msg = "What case law exists on time-bar?"
        _is_case_law_question_llm(msg)
        kwargs = mock_invoke.call_args[1]
        assert len(kwargs["messages"]) == 1
        assert kwargs["messages"][0]["role"] == "user"
        assert kwargs["messages"][0]["content"] == msg

    @patch("contract_agent.agent.llm_client.invoke")
    def test_timeout_temperature_max_tokens(self, mock_invoke):
        """Verify timeout=3.0, temperature=0.0, max_tokens=8."""
        mock_invoke.return_value = _mock_classifier_response("no")
        _is_case_law_question_llm("test")
        kwargs = mock_invoke.call_args[1]
        assert kwargs["timeout"] == 3.0
        assert kwargs["temperature"] == 0.0
        assert kwargs["max_tokens"] == 8

    def test_empty_string_returns_false(self):
        """Empty/None message returns False without making an LLM call."""
        assert _is_case_law_question_llm("") is False
        assert _is_case_law_question_llm(None) is False

    @patch("contract_agent.agent.llm_client.invoke")
    def test_arabic_text_classified(self, mock_invoke):
        """Arabic text that would never match old keywords but Sonnet
        says 'yes' -> gate opens. DEC-062 is language-agnostic."""
        mock_invoke.return_value = _mock_classifier_response("yes")
        arabic_msg = "هل هناك سوابق قضائية بشأن التحكيم في عقود البناء؟"
        assert _is_case_law_question_llm(arabic_msg) is True

    @patch("contract_agent.agent.llm_client.invoke")
    def test_chinese_text_classified(self, mock_invoke):
        """Chinese text that would never match old keywords but Sonnet
        says 'yes' -> gate opens."""
        mock_invoke.return_value = _mock_classifier_response("yes")
        chinese_msg = "关于建筑合同仲裁，有哪些相关的判例法？"
        assert _is_case_law_question_llm(chinese_msg) is True

    @patch("contract_agent.agent.llm_client.invoke")
    def test_no_text_block_in_response_returns_false(self, mock_invoke):
        """If the response has no text block, fail closed."""
        mock_invoke.return_value = {
            "content": [{"type": "tool_use", "id": "x", "name": "y", "input": {}}],
        }
        assert _is_case_law_question_llm("case law query?") is False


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
    in combination. DEC-062: condition 3 now uses the Sonnet LLM
    classifier instead of keyword matching."""

    def test_returns_false_with_no_searches(self):
        """Condition 1 fails: <2 searches."""
        msgs = _messages_with_n_searches(0)
        # LLM never called because condition 1 short-circuits
        assert _should_offer_external_search(
            msgs, "What case law applies?"
        ) is False

    def test_returns_false_with_one_search(self):
        """Condition 1 fails: only 1 search."""
        msgs = _messages_with_n_searches(1, ["LOW"])
        assert _should_offer_external_search(
            msgs, "What case law applies?"
        ) is False

    def test_returns_false_with_high_confidence(self):
        """Condition 2 fails: high confidence."""
        msgs = _messages_with_n_searches(2, ["HIGH", "HIGH"])
        assert _should_offer_external_search(
            msgs, "What case law applies?"
        ) is False

    def test_returns_false_with_medium_confidence(self):
        """Condition 2 fails: medium confidence."""
        msgs = _messages_with_n_searches(2, ["MEDIUM", "LOW"])
        assert _should_offer_external_search(
            msgs, "What case law applies?"
        ) is False

    @patch("contract_agent.agent.llm_client.invoke")
    def test_returns_false_when_classifier_says_no(self, mock_invoke):
        """Condition 3 fails: classifier says no."""
        mock_invoke.return_value = _mock_classifier_response("no")
        msgs = _messages_with_n_searches(2, ["LOW", "LOW"])
        assert _should_offer_external_search(
            msgs, "What does sub-clause 20.1 say?"
        ) is False

    @patch("contract_agent.agent.llm_client.invoke")
    def test_returns_true_with_all_conditions_met(self, mock_invoke):
        """All 5 conditions met: gate opens."""
        mock_invoke.return_value = _mock_classifier_response("yes")
        msgs = _messages_with_n_searches(2, ["LOW", "LOW"])
        assert _should_offer_external_search(
            msgs, "What case law exists on time-bar?"
        ) is True

    def test_master_killswitch_off_returns_false(self, monkeypatch):
        """Condition 4 fails: master killswitch off. LLM never called."""
        from contract_agent import config as cfg
        monkeypatch.setattr(cfg, "EXTERNAL_SEARCH_ENABLED", "false")
        msgs = _messages_with_n_searches(2, ["LOW", "LOW"])
        assert _should_offer_external_search(
            msgs, "What case law exists?"
        ) is False

    def test_all_providers_disabled_returns_false(self, monkeypatch):
        """Condition 5 fails: all providers disabled. LLM never called."""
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

    @patch("contract_agent.agent.llm_client.invoke")
    def test_calls_llm_classifier_not_keywords(self, mock_invoke):
        """DEC-062: verify the gate calls _is_case_law_question_llm
        (i.e. llm_client.invoke gets called) rather than keyword match."""
        mock_invoke.return_value = _mock_classifier_response("yes")
        msgs = _messages_with_n_searches(2, ["LOW", "LOW"])
        _should_offer_external_search(msgs, "Any relevant case law?")
        # The LLM classifier was called (conditions 1,2,4,5 passed)
        assert mock_invoke.called

    @patch("contract_agent.agent.llm_client.invoke")
    def test_classifier_failure_returns_false(self, mock_invoke):
        """DEC-062: classifier timeout/error -> fail-closed -> gate closed."""
        mock_invoke.side_effect = TimeoutError("timeout")
        msgs = _messages_with_n_searches(2, ["LOW", "LOW"])
        assert _should_offer_external_search(
            msgs, "case law question?"
        ) is False


# =============================================================
# DEC-047 + DEC-051 — _get_tools_for_call filter
# =============================================================


class TestGetToolsForCall:
    def test_external_dropped_when_gate_closed(self):
        """Default empty messages -> external dropped, 4 tools returned.
        Conditions 1,2 fail before LLM is ever called."""
        tools = _get_tools_for_call([{"role": "user", "content": "hi"}])
        names = {t["name"] for t in tools}
        assert "search_external_case_law" not in names
        assert len(tools) == 4

    @patch("contract_agent.agent.llm_client.invoke")
    def test_external_included_when_gate_opens(self, mock_invoke):
        mock_invoke.return_value = _mock_classifier_response("yes")
        msgs = _messages_with_n_searches(2, ["LOW", "LOW"])
        tools = _get_tools_for_call(msgs, "What case law on time-bar?")
        names = {t["name"] for t in tools}
        assert "search_external_case_law" in names

    @patch("contract_agent.agent.llm_client.invoke")
    def test_external_dropped_after_cap(self, mock_invoke):
        """DEC-051 -- after MAX_EXTERNAL_SEARCHES external calls, the
        tool is dropped even if the gate would otherwise open it."""
        mock_invoke.return_value = _mock_classifier_response("yes")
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

    @patch("contract_agent.agent.llm_client.invoke")
    def test_internal_and_external_caps_independent(self, mock_invoke):
        """Hitting MAX_SEARCHES does NOT drop the external tool when
        the gate is open, and vice versa."""
        mock_invoke.return_value = _mock_classifier_response("yes")
        # 2 internal searches with LOW confidence + case-law query
        msgs = _messages_with_n_searches(2, ["LOW", "LOW"])
        tools = _get_tools_for_call(msgs, "arbitration precedent")
        names = {t["name"] for t in tools}
        assert "search_contract" in names  # below cap
        assert "search_external_case_law" in names  # gate open


# =============================================================
# T02-TQ — Classifier cache hit test
# =============================================================


class TestClassifierCacheHit:
    """Verify the per-turn classifier cache avoids redundant LLM calls.

    The autouse _clear_classifier_cache fixture ensures a clean slate
    before each test."""

    @patch("contract_agent.agent.llm_client.invoke")
    def test_second_call_uses_cache(self, mock_invoke):
        """Call _is_case_law_question_llm twice with the same message.
        Second call must NOT invoke the LLM (cache hit)."""
        mock_invoke.return_value = _mock_classifier_response("yes")

        result1 = _is_case_law_question_llm("same message")
        assert result1 is True
        assert mock_invoke.call_count == 1

        result2 = _is_case_law_question_llm("same message")
        assert result2 is True
        # Still 1 -- second call used cache
        assert mock_invoke.call_count == 1

    @patch("contract_agent.agent.llm_client.invoke")
    def test_cache_clear_forces_new_call(self, mock_invoke):
        """After clearing the cache, the same message triggers a new
        LLM call."""
        mock_invoke.return_value = _mock_classifier_response("yes")

        _is_case_law_question_llm("same message")
        assert mock_invoke.call_count == 1

        # Clear cache and call again
        _classifier_cache.clear()
        _is_case_law_question_llm("same message")
        assert mock_invoke.call_count == 2
