"""
Tests for contract_agent/tools/orchestrator.py — event classifier handoff.

Run from project root:
    python -m pytest tests/test_orchestrator.py -v

What these tests verify:
    - determine_procedure returns a classification handoff, NOT hardcoded chains
    - Successful classification produces status='classified' + event_types + instruction
    - Empty event_types from classifier produce status='unclassified' + instruction
    - Classifier API failure produces status='classification_failed' + safe fallback
    - The deleted _map_events_to_chains helper is gone (regression guard)
    - Output JSON never contains matched_events / execution_plan /
      trigger_clauses keys — those were removed with the hardcoded chain table
    - Output instruction always tells the agent to use search_contract next
"""
import json
from unittest.mock import patch, MagicMock

import pytest

from contract_agent.tools import orchestrator
from contract_agent.tools.orchestrator import determine_procedure


# =============================================================
# Shared mocks
# =============================================================


@pytest.fixture
def empty_data_source():
    """A data_source.search() that returns [] — no contract excerpts."""
    ds = MagicMock()
    ds.search.return_value = []
    return ds


@pytest.fixture
def populated_data_source():
    """A data_source.search() that returns one HIGH-confidence excerpt."""
    ds = MagicMock()
    ds.search.return_value = [
        {
            "text": "Sub-clause 18.2 Exceptional Events. Notice within 14 days.",
            "source": "contract.pdf",
            "heading": "18.2 Exceptional Events",
            "confidence": "HIGH",
            "distance": 0.30,
            "doc_type": "prose",
            "pages": [8],
        }
    ]
    return ds


def _mock_classifier_response(event_types, reasoning):
    """Build a fake llm_client.invoke() response.

    After the ADR #15 Bedrock migration, the orchestrator goes through
    llm_client.invoke() which returns an Anthropic-format dict. The
    ``content`` list holds block dicts with a ``text`` key, not
    attribute access. This fixture matches that shape so tests exercise
    the production wire format rather than SDK attribute access.
    """
    text = json.dumps({"event_types": event_types, "reasoning": reasoning})
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "eu.anthropic.claude-sonnet-4-6",
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 20},
    }


# =============================================================
# Structural guard — deleted helper must stay deleted
# =============================================================


class TestHardcodedChainMappingRemoved:
    """Regression guards against resurrecting hardcoded chain mapping."""

    def test_map_events_to_chains_helper_is_gone(self):
        """The _map_events_to_chains helper was removed with hardcoded.py.
        Contract (ADR #6, DEC-019): there is no hardcoded chain table.
        If someone resurrects this helper, the copyright exposure returns."""
        assert not hasattr(orchestrator, "_map_events_to_chains")

    def test_output_never_contains_hardcoded_chain_fields(self, populated_data_source):
        """determine_procedure output must not contain any field that
        implied hardcoded chain mapping: matched_events, execution_plan,
        trigger_clauses, assess_clauses. These fields existed before the
        content-strip rebrand and must not come back without explicit
        ADR reopening."""
        with patch("contract_agent.tools.orchestrator.llm_client.invoke") as mock_invoke:
            mock_invoke.return_value = _mock_classifier_response(
                ["exceptional_event"],
                "Flood matches exceptional_event per contract excerpt.",
            )
            raw = determine_procedure(
                "heavy rain caused site flooding",
                "2026-03-15",
                populated_data_source,
            )
            result = json.loads(raw)

        forbidden_keys = {"matched_events", "execution_plan", "trigger_clauses",
                          "assess_clauses", "total_notices"}
        for key in forbidden_keys:
            assert key not in result, (
                f"Forbidden hardcoded-chain field '{key}' found in "
                f"determine_procedure output: {result}"
            )


# =============================================================
# Successful classification handoff
# =============================================================


class TestSuccessfulClassification:
    """Tests for the classified-event handoff path."""

    def test_classified_shape(self, populated_data_source):
        """Successful classification returns status=classified with the
        expected fields."""
        with patch("contract_agent.tools.orchestrator.llm_client.invoke") as mock_invoke:
            mock_invoke.return_value = _mock_classifier_response(
                ["exceptional_event", "variation_order"],
                "Flood plus employer variation order.",
            )
            raw = determine_procedure(
                "flood + employer issued a variation",
                "2026-03-15",
                populated_data_source,
            )
            result = json.loads(raw)

        assert result["status"] == "classified"
        assert result["event_types"] == ["exceptional_event", "variation_order"]
        assert result["reasoning"]
        assert result["contract_context_used"] is True
        assert result["event_date"] == "2026-03-15"
        assert "instruction" in result
        assert "search_contract" in result["instruction"].lower()

    def test_no_contract_context_flagged_in_output(self, empty_data_source):
        """When no HIGH/MEDIUM search results exist, contract_context_used
        is False and the classification still proceeds (on the event
        description alone)."""
        with patch("contract_agent.tools.orchestrator.llm_client.invoke") as mock_invoke:
            mock_invoke.return_value = _mock_classifier_response(
                ["payment_overdue"],
                "Invoice overdue per user description.",
            )
            raw = determine_procedure(
                "employer has not paid invoice 3 months",
                "2026-03-15",
                empty_data_source,
            )
            result = json.loads(raw)

        assert result["status"] == "classified"
        assert result["contract_context_used"] is False
        assert "instruction" in result


# =============================================================
# Unclassified handoff
# =============================================================


class TestUnclassified:
    """Tests for the empty-event-types fallback path."""

    def test_unclassified_shape(self, empty_data_source):
        """When the classifier returns an empty event_types list, the
        output status is 'unclassified' and the instruction still tells
        the agent to use search_contract."""
        with patch("contract_agent.tools.orchestrator.llm_client.invoke") as mock_invoke:
            mock_invoke.return_value = _mock_classifier_response(
                [],
                "Could not map event to a known type.",
            )
            raw = determine_procedure(
                "something unusual happened",
                "2026-03-15",
                empty_data_source,
            )
            result = json.loads(raw)

        assert result["status"] == "unclassified"
        assert result["event_types"] == []
        assert result["reasoning"]
        assert "search_contract" in result["instruction"].lower()


# =============================================================
# Classification failure
# =============================================================


class TestClassificationFailure:
    """Tests for the API-failure fallback path."""

    def test_classifier_exception_returns_safe_fallback(self, empty_data_source):
        """When the classifier API call raises, determine_procedure
        returns a structured fallback with status='classification_failed'
        and an instruction telling the agent to use search_contract
        directly. No exception is propagated."""
        with patch("contract_agent.tools.orchestrator.llm_client.invoke") as mock_invoke:
            mock_invoke.side_effect = Exception("API down")
            raw = determine_procedure(
                "contractor hit by truck",
                "2026-03-15",
                empty_data_source,
            )
            result = json.loads(raw)

        assert result["status"] == "classification_failed"
        assert result["event_types"] == []
        assert "instruction" in result
        assert "search_contract" in result["instruction"].lower()
