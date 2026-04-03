"""
Tests for fidic_agent/data/hardcoded.py — HardcodedSource fallback data.

Run from project root:
    python -m pytest tests/test_hardcoded.py -v

What these tests verify:
    - DEADLINES dict has expected clauses (20.2.1, 8.5, etc.)
    - CHAINS dict has expected event types
    - get_deadline returns correct data for known clause, None for unknown
    - get_chain returns correct data for known type, None for unknown
    - search() returns empty list (hardcoded source has no documents)
"""

import pytest

from fidic_agent.data.hardcoded import HardcodedSource


@pytest.fixture
def source():
    """A fresh HardcodedSource instance."""
    return HardcodedSource()


# =============================================================
# DEADLINES dict structure
# =============================================================


class TestDeadlinesDict:
    """Tests for the DEADLINES class attribute containing standard FIDIC deadlines."""

    def test_has_expected_clauses(self, source):
        """DEADLINES dict must contain all standard Silver Book deadline clauses."""
        expected_clauses = ["20.2.1", "8.5", "20.2.4", "13.3.1", "3.5.3", "14.7", "18.2"]
        for clause in expected_clauses:
            assert clause in source.DEADLINES, f"Missing clause {clause} in DEADLINES"

    def test_clause_20_2_1_has_28_days(self, source):
        """Clause 20.2.1 (Notice of Claim) has 28-day deadline."""
        d = source.DEADLINES["20.2.1"]
        assert d["days"] == 28
        assert "description" in d
        assert "description_bg" in d

    def test_clause_8_5_has_28_days(self, source):
        """Clause 8.5 (Extension of Time) has 28-day deadline."""
        assert source.DEADLINES["8.5"]["days"] == 28

    def test_clause_18_2_has_14_days(self, source):
        """Clause 18.2 (Exceptional Event notice) has 14-day deadline."""
        assert source.DEADLINES["18.2"]["days"] == 14

    def test_clause_11_1_has_none_days(self, source):
        """Clause 11.1 (Defects) has no fixed deadline (days=None)."""
        assert source.DEADLINES["11.1"]["days"] is None

    def test_all_deadlines_have_bilingual_descriptions(self, source):
        """Every deadline entry must have both description and description_bg."""
        for clause, data in source.DEADLINES.items():
            assert "description" in data, f"Clause {clause} missing description"
            assert "description_bg" in data, f"Clause {clause} missing description_bg"


# =============================================================
# CHAINS dict structure
# =============================================================


class TestChainsDict:
    """Tests for the CHAINS class attribute containing procedural event chains."""

    def test_has_expected_event_types(self, source):
        """CHAINS dict must contain expected event type keys."""
        expected_types = [
            "exceptional_event", "eot_rejected", "variation_order",
            "defect_notice", "payment_overdue", "safety_incident",
        ]
        for event_type in expected_types:
            assert event_type in source.CHAINS, f"Missing event type {event_type} in CHAINS"

    def test_each_chain_has_triggers(self, source):
        """Every chain entry must have a triggers list."""
        for event_type, data in source.CHAINS.items():
            assert "triggers" in data, f"Chain {event_type} missing triggers"
            assert isinstance(data["triggers"], list), f"Chain {event_type} triggers must be a list"

    def test_each_chain_has_bilingual_descriptions(self, source):
        """Every chain entry must have description and description_bg."""
        for event_type, data in source.CHAINS.items():
            assert "description" in data, f"Chain {event_type} missing description"
            assert "description_bg" in data, f"Chain {event_type} missing description_bg"

    def test_exceptional_event_triggers_18_2_and_8_5(self, source):
        """Exceptional event chain triggers clauses 18.2 and 8.5."""
        chain = source.CHAINS["exceptional_event"]
        assert "18.2" in chain["triggers"]
        assert "8.5" in chain["triggers"]


# =============================================================
# get_deadline
# =============================================================


class TestGetDeadline:
    """Tests for get_deadline() — direct clause lookup."""

    def test_known_clause_returns_data(self, source):
        """get_deadline for a known clause returns its deadline dict."""
        result = source.get_deadline("20.2.1")
        assert result is not None
        assert result["days"] == 28
        assert "description" in result

    def test_unknown_clause_returns_none(self, source):
        """get_deadline for an unknown clause returns None."""
        result = source.get_deadline("99.99.99")
        assert result is None

    def test_empty_clause_returns_none(self, source):
        """get_deadline with empty string returns None."""
        result = source.get_deadline("")
        assert result is None


# =============================================================
# get_chain
# =============================================================


class TestGetChain:
    """Tests for get_chain() — event type lookup."""

    def test_known_type_returns_data(self, source):
        """get_chain for a known event type returns its chain dict."""
        result = source.get_chain("exceptional_event")
        assert result is not None
        assert "triggers" in result
        assert "description" in result

    def test_unknown_type_returns_none(self, source):
        """get_chain for an unknown event type returns None."""
        result = source.get_chain("nonexistent_event")
        assert result is None


# =============================================================
# search() — empty in hardcoded mode
# =============================================================


class TestSearch:
    """Tests for search() — hardcoded source has no documents."""

    def test_search_returns_empty_list(self, source):
        """search() always returns empty list in hardcoded mode.
        Contract: HardcodedSource has no document corpus to search."""
        result = source.search("clause 20 deadline")
        assert result == []

    def test_search_with_any_query_returns_empty(self, source):
        """Any query returns empty — hardcoded source is not searchable."""
        assert source.search("force majeure", top_k=10) == []
        assert source.search("", top_k=1) == []
