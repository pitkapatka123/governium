"""
Tests for EU AI Act Art.50 Output Decorator.

Run from project root:
    python -m pytest tests/ -v

What these tests verify:
    - Every AI response carries the required ai_disclosure block
    - All mandatory fields are present and correctly typed
    - Timestamps are UTC (Art.50 requires traceable generation time)
    - Original content passes through unmodified
    - Audit records contain hash for tamper detection
    - Edge cases: empty content, unicode/Bulgarian text, long content
"""

from contract_agent.compliance import decorate_output, build_audit_record


# === Core marker tests ===

def test_marker_present():
    """ai_disclosure.marker must be exactly '[AI-ASSISTED DOCUMENT]'."""
    result = decorate_output("Test content")
    assert result["ai_disclosure"]["marker"] == "[AI-ASSISTED DOCUMENT]"


def test_standard_field():
    """ai_disclosure.standard must reference EU-AI-ACT-ART50."""
    result = decorate_output("Test")
    assert result["ai_disclosure"]["standard"] == "EU-AI-ACT-ART50"


def test_model_field_present():
    """ai_disclosure.model must be a non-empty string (actual model from config)."""
    result = decorate_output("Test")
    assert isinstance(result["ai_disclosure"]["model"], str)
    assert len(result["ai_disclosure"]["model"]) > 0


def test_version_field():
    """Schema version must be present for forward compatibility."""
    result = decorate_output("Test")
    assert result["ai_disclosure"]["version"] == "1.0"


# === Timestamp tests ===

def test_generated_at_is_utc():
    """Art.50 requires traceable generation time. Must be UTC ISO 8601."""
    result = decorate_output("Test")
    ts = result["ai_disclosure"]["generated_at"]
    assert "+00:00" in ts or ts.endswith("Z")


def test_generated_at_is_iso8601():
    """Timestamp must parse as valid ISO 8601."""
    from datetime import datetime
    result = decorate_output("Test")
    ts = result["ai_disclosure"]["generated_at"]
    # This will raise ValueError if not valid ISO 8601
    parsed = datetime.fromisoformat(ts)
    assert parsed is not None


# === Content preservation tests ===

def test_content_preserved():
    """Original AI output must pass through unmodified."""
    original = "Съгласно подклауза 8.5, Изпълнителят има право на удължаване."
    result = decorate_output(original)
    assert result["content"] == original


def test_empty_content():
    """Empty responses still get decorated (edge case: tool-only responses)."""
    result = decorate_output("")
    assert result["ai_disclosure"]["marker"] == "[AI-ASSISTED DOCUMENT]"
    assert result["content"] == ""


def test_long_content():
    """Large responses must not be truncated by the decorator."""
    long_text = "А" * 50_000
    result = decorate_output(long_text)
    assert len(result["content"]) == 50_000


# === Structure tests ===

def test_top_level_keys():
    """Response must have exactly ai_disclosure and content at top level."""
    result = decorate_output("Test")
    assert set(result.keys()) == {"ai_disclosure", "content"}


def test_disclosure_has_all_required_fields():
    """All five Art.50 fields must be present."""
    result = decorate_output("Test")
    required = {"marker", "standard", "model", "generated_at", "version"}
    assert set(result["ai_disclosure"].keys()) == required


# === Audit record tests ===

def test_audit_record_has_hash():
    """Audit must include content hash for tamper detection."""
    record = build_audit_record("Test content")
    assert "content_hash" in record
    assert len(record["content_hash"]) == 64  # full SHA-256 (Phase 2, compliance #83)


def test_audit_record_has_model():
    """Audit must log which model generated the content."""
    record = build_audit_record("Test")
    assert "model" in record
    assert len(record["model"]) > 0


def test_audit_record_has_timestamp():
    """Audit must have UTC timestamp."""
    record = build_audit_record("Test")
    assert "+00:00" in record["generated_at"] or record["generated_at"].endswith("Z")


def test_audit_hash_deterministic():
    """Same content must produce same hash (for verification)."""
    r1 = build_audit_record("Identical content")
    r2 = build_audit_record("Identical content")
    assert r1["content_hash"] == r2["content_hash"]


def test_audit_hash_differs_for_different_content():
    """Different content must produce different hashes."""
    r1 = build_audit_record("Content A")
    r2 = build_audit_record("Content B")
    assert r1["content_hash"] != r2["content_hash"]


def test_audit_content_length():
    """Audit records content length without storing full text."""
    record = build_audit_record("12345")
    assert record["content_length"] == 5


# === Phase 2: Extended audit record fields ===

def test_audit_record_session_id():
    """Audit record must include session_id for traceability."""
    record = build_audit_record("Test", session_id="sess-123")
    assert record["session_id"] == "sess-123"


def test_audit_record_session_id_default():
    """Audit record session_id defaults to empty string."""
    record = build_audit_record("Test")
    assert record["session_id"] == ""


def test_audit_record_prompt_version():
    """Audit record must include prompt_version for reproducibility."""
    record = build_audit_record("Test", prompt_version="2026-03-01-v1")
    assert record["prompt_version"] == "2026-03-01-v1"


def test_audit_record_prompt_version_default():
    """Audit record prompt_version defaults to empty string."""
    record = build_audit_record("Test")
    assert record["prompt_version"] == ""


def test_audit_record_tier():
    """Audit record must include confidence tier."""
    record = build_audit_record("Test", tier="TIER 1")
    assert record["tier"] == "TIER 1"


def test_audit_record_tier_default():
    """Audit record tier defaults to empty string."""
    record = build_audit_record("Test")
    assert record["tier"] == ""


def test_audit_record_tools_called():
    """Audit record must include list of tools called."""
    record = build_audit_record("Test", tools_called=["search_contract", "calculate_deadline"])
    assert record["tools_called"] == ["search_contract", "calculate_deadline"]


def test_audit_record_tools_called_default():
    """Audit record tools_called defaults to empty list."""
    record = build_audit_record("Test")
    assert record["tools_called"] == []


def test_audit_record_all_fields_together():
    """Audit record must include all Phase 2 fields when provided."""
    record = build_audit_record(
        "Response text",
        session_id="s-42",
        prompt_version="v2",
        tier="TIER 2",
        tools_called=["search_contract"],
    )
    assert record["session_id"] == "s-42"
    assert record["prompt_version"] == "v2"
    assert record["tier"] == "TIER 2"
    assert record["tools_called"] == ["search_contract"]
    # Original fields still present
    assert "content_hash" in record
    assert "model" in record
    assert "generated_at" in record
    assert record["content_length"] == len("Response text")
