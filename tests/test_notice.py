"""
Tests for contract_agent/tools/notice.py — bilingual contractual notice generator.

Run from project root:
    python -m pytest tests/test_notice.py -v

What these tests verify:
    - generate_notice with full classification produces bilingual notice
    - generate_notice uses project_name from classification_json
    - generate_notice uses contractor_name from classification_json
    - generate_notice falls back to placeholders when fields missing
    - generate_notice handles None due_date (no fixed deadline)
    - generate_notice with invalid JSON returns error
    - generate_notice output contains no hardcoded project names
    - generate_notice output contains no brand-specific contract-standard
      default (no "FIDIC Conditions of Contract" default leak)
    - generate_notice sets DRAFT status
"""

import json

import pytest

from contract_agent.tools.notice import generate_notice


# Full classification fixture with all expected fields
@pytest.fixture
def full_classification():
    """A complete classification dict with all fields populated.
    Represents the model's output after searching contract data."""
    return {
        "clause": "8.5",
        "notice_type": "Extension of Time Claim",
        "notice_type_bg": "Претенция за удължаване на срока",
        "due_date": "2026-05-01",
        "days_remaining": 28,
        "summary": "Rain delays impacted foundation works for 14 calendar days.",
        "summary_bg": "Дъждовните закъснения повлияха на фундаментните работи за 14 календарни дни.",
        "primary_action": "Submit supporting documentation within 28 days.",
        "primary_action_bg": "Подайте подкрепяща документация в рамките на 28 дни.",
        "responsible_level": "Contract",
        "deadline_urgency": "HIGH",
        "project_name": "Solar Park Kozloduy",
        "project_name_bg": "Соларен парк Козлодуй",
        "contractor_name": "EnergoBuild AD",
        "contractor_name_bg": "ЕнергоБилд АД",
        "location": "Kozloduy, Bulgaria",
        "location_bg": "Козлодуй, България",
        "contract_description": "EPC Contract for 50MW Solar Installation",
        "contract_description_bg": "EPC Договор за 50MW соларна инсталация",
        "contract_type": "Custom EPC Contract 2017",
        "contract_type_bg": "Персонализиран EPC договор 2017",
    }


@pytest.fixture
def minimal_classification():
    """A minimal classification dict with only the clause field.
    All other fields should fall back to placeholders."""
    return {"clause": "20.2.1"}


# =============================================================
# Bilingual output
# =============================================================


class TestBilingualOutput:
    """Tests for bilingual (EN + BG) notice generation."""

    def test_full_classification_produces_bilingual_notice(self, full_classification):
        """Full classification data should produce both EN and BG notices.
        Contract (ADR #6): zero hardcoded contract-standard content.
        All project details come from the classification_json."""
        raw = generate_notice(json.dumps(full_classification))
        result = json.loads(raw)
        assert "notice_en" in result
        assert "notice_bg" in result
        # EN notice should contain English content
        assert "Extension of Time" in result["notice_en"]
        assert "Sub-clause 8.5" in result["notice_en"]
        # BG notice should contain Bulgarian content
        assert "Подклауза 8.5" in result["notice_bg"]
        assert "Претенция за удължаване" in result["notice_bg"]


# =============================================================
# Project-specific fields from classification_json
# =============================================================


class TestProjectFields:
    """Tests for parameterized project fields (no hardcoding)."""

    def test_uses_project_name_from_classification(self, full_classification):
        """project_name from classification_json must appear in the notice.
        Contract (ADR #6, whitepaper Phase 5): multi-tenant — each
        project has its own name, not a shared hardcoded string."""
        raw = generate_notice(json.dumps(full_classification))
        result = json.loads(raw)
        assert "Solar Park Kozloduy" in result["notice_en"]
        assert "Соларен парк Козлодуй" in result["notice_bg"]

    def test_uses_contractor_name_from_classification(self, full_classification):
        """contractor_name from classification_json must appear in the notice.
        Contract: each project's contractor is different — the model fills
        this from search results."""
        raw = generate_notice(json.dumps(full_classification))
        result = json.loads(raw)
        assert "EnergoBuild AD" in result["notice_en"]
        assert "ЕнергоБилд АД" in result["notice_bg"]

    def test_falls_back_to_placeholders_when_fields_missing(self, minimal_classification):
        """Missing project fields should produce placeholder text, not errors.
        Contract: placeholders signal to the engineer that contract data
        is needed, rather than inserting incorrect hardcoded values."""
        raw = generate_notice(json.dumps(minimal_classification))
        result = json.loads(raw)
        # English placeholders
        assert "[Project Name per Contract Data]" in result["notice_en"]
        assert "[Contractor Name per Contract Data]" in result["notice_en"]
        # Bulgarian placeholders
        assert "[Наименование на проекта съгласно Договорните данни]" in result["notice_bg"]


# =============================================================
# None due_date handling
# =============================================================


class TestDueDateHandling:
    """Tests for clauses without fixed contractual deadlines."""

    def test_none_due_date_uses_no_fixed_deadline_text(self, full_classification):
        """When due_date is None, the notice should use 'No fixed deadline' text.
        Contract: clauses like 11.1 (Defects) have no time limit — the
        notice must say 'prompt action required' instead of a date."""
        full_classification["due_date"] = None
        full_classification["days_remaining"] = None
        raw = generate_notice(json.dumps(full_classification))
        result = json.loads(raw)
        assert "No fixed contractual deadline" in result["notice_en"]
        assert "Няма фиксиран договорен срок" in result["notice_bg"]


# =============================================================
# Invalid input
# =============================================================


class TestInvalidInput:
    """Tests for error handling on bad input."""

    def test_invalid_json_returns_error(self):
        """Malformed JSON should return an error dict, not crash.
        Contract: the model may pass garbled classification data — we
        return a structured error for the agent to handle."""
        raw = generate_notice("this is { not valid json !!!")
        result = json.loads(raw)
        assert "error" in result


# =============================================================
# No hardcoded project names
# =============================================================


class TestNoHardcodedProjects:
    """Tests ensuring zero hardcoded project-specific content (ADR #6)."""

    def test_no_hardcoded_fec_popovich(self, full_classification):
        """Output must never contain 'FEC Popovich' hardcoded string.
        Contract (ADR #6): the original codebase had 'FEC Popovich'
        hardcoded. Multi-tenant requires all project names to come
        from classification_json."""
        raw = generate_notice(json.dumps(full_classification))
        assert "FEC Popovich" not in raw
        assert "fec popovich" not in raw.lower()

    def test_no_hardcoded_solar_park_popovich(self, full_classification):
        """Output must never contain 'SOLAR PARK POPOVICH' hardcoded string.
        Contract: same as above — project name must be parameterized."""
        raw = generate_notice(json.dumps(full_classification))
        assert "SOLAR PARK POPOVICH" not in raw
        assert "solar park popovich" not in raw.lower()

    def test_no_hardcoded_project_in_minimal(self, minimal_classification):
        """Even with minimal input, output should use placeholders, not
        hardcoded project names.
        Contract: the fallback path must also be clean of hardcoded values."""
        raw = generate_notice(json.dumps(minimal_classification))
        assert "FEC Popovich" not in raw
        assert "SOLAR PARK POPOVICH" not in raw
        assert "Popovich" not in raw


# =============================================================
# DRAFT status
# =============================================================


class TestDraftStatus:
    """Tests for DRAFT status marking."""

    def test_sets_draft_status(self, full_classification):
        """Generated notice must have DRAFT status.
        Contract: AI-generated legal documents require human review and
        authorized signature before sending. DRAFT status prevents
        accidental transmission of unreviewed notices."""
        raw = generate_notice(json.dumps(full_classification))
        result = json.loads(raw)
        assert "DRAFT" in result["status"]
        assert "ЧЕРНОВА" in result["status_bg"]


# =============================================================
# No project data leaks — clause-only input
# =============================================================


class TestNoProjectDataLeaks:
    """Verify that generate_notice with ONLY a clause field produces
    output containing NO project-specific strings — only placeholders."""

    # Project-specific strings that must NEVER appear in clause-only output
    _FORBIDDEN_STRINGS = [
        "FEC Popovich", "Solar Park Popovich", "Popovich",
        "Kozloduy", "EnergoBuild",
        "FEC", "Solenova",
    ]

    def test_clause_only_has_no_project_data(self, minimal_classification):
        """With only clause field, output must contain only placeholder text.
        Contract (ADR #6): multi-tenant safety — clause-only input must
        never leak project-specific data from hardcoded defaults."""
        raw = generate_notice(json.dumps(minimal_classification))
        result = json.loads(raw)
        full_text = result["notice_en"] + result["notice_bg"]

        for forbidden in self._FORBIDDEN_STRINGS:
            assert forbidden not in full_text, (
                f"Forbidden project-specific string '{forbidden}' found in clause-only notice output"
            )

    def test_clause_only_uses_placeholder_brackets(self, minimal_classification):
        """Clause-only output must use [bracketed] placeholders for all
        project fields so the user knows to fill them in."""
        raw = generate_notice(json.dumps(minimal_classification))
        result = json.loads(raw)
        # EN placeholders
        assert "[Project Name per Contract Data]" in result["notice_en"]
        assert "[Contractor Name per Contract Data]" in result["notice_en"]
        assert "[Location per Contract Data]" in result["notice_en"]
        assert "[Contract Description per Contract Data]" in result["notice_en"]
        # BG placeholders
        assert "[Наименование на проекта съгласно Договорните данни]" in result["notice_bg"]
        assert "[Наименование на Изпълнителя съгласно Договорните данни]" in result["notice_bg"]

    def test_clause_only_contract_type_is_generic_placeholder(self, minimal_classification):
        """With no contract_type supplied, the notice must use a generic
        bracketed placeholder — NOT a brand-specific default.
        Contract (de-FIDIC pivot): the previous default was
        'FIDIC Conditions of Contract'. That default is the exact kind
        of brand leak we are removing."""
        import re
        raw = generate_notice(json.dumps(minimal_classification))
        result = json.loads(raw)
        full_text = result["notice_en"] + result["notice_bg"]

        fidic_re = re.compile(
            r"(?:F[\.\-_ ]?I[\.\-_ ]?D[\.\-_ ]?I[\.\-_ ]?C|Ф[\.\-_ ]?И[\.\-_ ]?Д[\.\-_ ]?И[\.\-_ ]?К)",
            re.IGNORECASE,
        )
        match = fidic_re.search(full_text)
        assert match is None, (
            f"FIDIC reference found in clause-only notice output: "
            f"{match.group() if match else None!r}"
        )
        # And the generic placeholder must be visible instead
        assert "[Contract Standard per Contract Data]" in result["notice_en"]
        assert "[Договорен стандарт съгласно Договорните данни]" in result["notice_bg"]
