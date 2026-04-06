"""
Tests for contract_agent/tools/deadline.py — deadline calculation engine.

Run from project root:
    python -m pytest tests/test_deadline.py -v

What these tests verify:
    - Valid date + known clause returns correct deadline JSON
    - Invalid date format returns error
    - Unknown clause returns UNKNOWN urgency
    - None-days clause (like 11.1) returns MANUAL_REVIEW
    - Urgency thresholds: EXPIRED (past), CRITICAL (<=3d), HIGH (<=7d),
      MEDIUM (<=14d), LOW (>14d)
"""

import json
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest

from contract_agent.tools.deadline import calculate_deadline


# =============================================================
# Helpers
# =============================================================


def _make_data_source(deadline_data=None):
    """Build a mock data_source with a configurable get_deadline."""
    ds = MagicMock()
    ds.get_deadline.return_value = deadline_data
    return ds


def _today():
    return datetime.now().date()


# =============================================================
# Valid date + known clause
# =============================================================


class TestValidDeadlineCalculation:
    """Tests for correct deadline JSON output with valid inputs."""

    def test_valid_date_and_known_clause_returns_deadline(self):
        """Known clause with numeric days returns complete deadline JSON."""
        event_date = _today().isoformat()
        lookup = {
            "days": 28,
            "description": "Notice of Claim",
            "description_bg": "Уведомление за претенция",
        }
        ds = _make_data_source(lookup)

        raw = calculate_deadline(event_date, "20.2.1", ds)
        result = json.loads(raw)

        assert result["clause"] == "20.2.1"
        assert result["deadline_days"] == 28
        assert result["due_date"] is not None
        assert result["days_remaining"] == 28
        assert result["urgency"] == "LOW"  # 28 > 14
        assert result["event_date"] == event_date
        assert result["today"] == _today().isoformat()

    def test_due_date_calculation_is_correct(self):
        """due_date should be event_date + deadline_days."""
        event_date = "2026-03-01"
        lookup = {"days": 28, "description": "Test", "description_bg": "Тест"}
        ds = _make_data_source(lookup)

        raw = calculate_deadline(event_date, "20.2.1", ds)
        result = json.loads(raw)

        assert result["due_date"] == "2026-03-29"  # March 1 + 28 days


# =============================================================
# Invalid date format
# =============================================================


class TestInvalidDateFormat:
    """Tests for error handling on bad date input."""

    def test_invalid_date_returns_error(self):
        """Non-YYYY-MM-DD date format returns error JSON."""
        ds = _make_data_source()
        raw = calculate_deadline("01/03/2026", "20.2.1", ds)
        result = json.loads(raw)
        assert "error" in result
        assert "Invalid date format" in result["error"]
        assert result["received"] == "01/03/2026"

    def test_garbage_date_returns_error(self):
        """Completely invalid date string returns error JSON."""
        ds = _make_data_source()
        raw = calculate_deadline("not-a-date", "20.2.1", ds)
        result = json.loads(raw)
        assert "error" in result


# =============================================================
# Unknown clause
# =============================================================


class TestUnknownClause:
    """Tests for clauses not found in the data source."""

    def test_unknown_clause_returns_unknown_urgency(self):
        """Clause not in data source returns UNKNOWN urgency and a warning."""
        ds = _make_data_source(None)
        raw = calculate_deadline("2026-04-01", "99.99", ds)
        result = json.loads(raw)
        assert result["urgency"] == "UNKNOWN"
        assert result["clause"] == "99.99"
        assert result["deadline_days"] is None
        assert result["due_date"] is None
        assert "warning" in result
        assert "99.99" in result["warning"]


# =============================================================
# None-days clause (MANUAL_REVIEW)
# =============================================================


class TestNoneDaysClause:
    """Tests for clauses without fixed deadlines (days=None)."""

    def test_none_days_returns_manual_review(self):
        """Clauses like 11.1 (Defects) with days=None return MANUAL_REVIEW."""
        lookup = {
            "days": None,
            "description": "Defects - no fixed deadline",
            "description_bg": "Дефекти - без фиксиран срок",
        }
        ds = _make_data_source(lookup)

        raw = calculate_deadline("2026-04-01", "11.1", ds)
        result = json.loads(raw)

        assert result["urgency"] == "MANUAL_REVIEW"
        assert result["clause"] == "11.1"
        assert result["deadline_days"] is None
        assert result["due_date"] is None
        assert result["days_remaining"] is None
        assert "warning" in result
        assert "no fixed deadline" in result["warning"]


# =============================================================
# Urgency thresholds
# =============================================================


class TestUrgencyThresholds:
    """Tests for urgency level calculation based on days remaining."""

    def _calc_with_remaining(self, days_remaining):
        """Helper: create a scenario with exactly N days remaining."""
        today = _today()
        # Work backwards: due_date = today + days_remaining
        # event_date = due_date - deadline_days, with deadline_days = 28
        due_date = today + timedelta(days=days_remaining)
        event_date = due_date - timedelta(days=28)
        lookup = {"days": 28, "description": "Test", "description_bg": "Тест"}
        ds = _make_data_source(lookup)
        raw = calculate_deadline(event_date.isoformat(), "20.2.1", ds)
        return json.loads(raw)

    def test_expired_when_past_due(self):
        """days_remaining <= 0 yields EXPIRED urgency."""
        result = self._calc_with_remaining(0)
        assert result["urgency"] == "EXPIRED"

        result_negative = self._calc_with_remaining(-5)
        assert result_negative["urgency"] == "EXPIRED"

    def test_critical_when_3_days_or_less(self):
        """days_remaining 1-3 yields CRITICAL urgency."""
        for days in (1, 2, 3):
            result = self._calc_with_remaining(days)
            assert result["urgency"] == "CRITICAL", f"Expected CRITICAL for {days} days remaining"

    def test_high_when_4_to_7_days(self):
        """days_remaining 4-7 yields HIGH urgency."""
        for days in (4, 5, 6, 7):
            result = self._calc_with_remaining(days)
            assert result["urgency"] == "HIGH", f"Expected HIGH for {days} days remaining"

    def test_medium_when_8_to_14_days(self):
        """days_remaining 8-14 yields MEDIUM urgency."""
        for days in (8, 10, 14):
            result = self._calc_with_remaining(days)
            assert result["urgency"] == "MEDIUM", f"Expected MEDIUM for {days} days remaining"

    def test_low_when_over_14_days(self):
        """days_remaining > 14 yields LOW urgency."""
        result = self._calc_with_remaining(15)
        assert result["urgency"] == "LOW"

        result_far = self._calc_with_remaining(100)
        assert result_far["urgency"] == "LOW"
