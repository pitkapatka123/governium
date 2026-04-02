"""
Tests for system prompt YAML, loader, and DEC-019 compliance.

Run from project root:
    python -m pytest tests/test_system_prompt.py -v

What these tests verify:
    - YAML loads without error and has required structure
    - Version string follows semantic versioning (whitepaper #77)
    - Prompt enforces DEC-019: zero FIDIC training knowledge
    - Prompt does NOT contain hardcoded project names (multi-tenant)
    - Prompt DOES contain knowledge boundary phrases
    - Empty contract_context works (no crash)
    - Provided contract_context is injected correctly
    - local_context.yaml loads for dev mode
    - No PII in prompt (whitepaper #78)
    - PROMPT_VERSION matches YAML version field
"""

import re
import pytest

from fidic_agent.prompts.system_prompt import (
    build_system_prompt,
    load_local_context,
    PROMPT_VERSION,
    _PROMPT_DATA,
)


# =============================================================
# YAML structure and versioning (whitepaper #77)
# =============================================================

class TestYAMLStructure:
    """Tests for system_prompt.yaml structure and versioning."""

    def test_yaml_loads_successfully(self):
        """YAML file must parse without error.
        Contract: a syntax error in the prompt YAML breaks the entire agent."""
        assert _PROMPT_DATA is not None
        assert "version" in _PROMPT_DATA
        assert "sections" in _PROMPT_DATA

    def test_version_is_semantic(self):
        """Version must follow X.Y.Z semantic versioning.
        Contract (whitepaper #77): prompt changes are versioned for audit trail."""
        assert re.match(r"^\d+\.\d+\.\d+$", PROMPT_VERSION)

    def test_prompt_version_matches_yaml(self):
        """PROMPT_VERSION constant must match the YAML file's version field.
        Contract: no divergence between exposed constant and source of truth."""
        assert PROMPT_VERSION == _PROMPT_DATA["version"]

    def test_all_required_sections_present(self):
        """YAML must contain all required sections.
        Contract: missing a section means missing a behavioral constraint."""
        required = {
            "identity", "knowledge_boundary", "language",
            "tools", "accuracy", "error_handling", "zut_rules",
        }
        assert required.issubset(set(_PROMPT_DATA["sections"].keys()))


# =============================================================
# DEC-019: Zero FIDIC training knowledge
# =============================================================

class TestDEC019Compliance:
    """Tests for the knowledge boundary — the most critical compliance check."""

    def test_prompt_does_not_tell_claude_to_use_fidic_knowledge(self):
        """Prompt must NEVER say 'FIDIC Silver Book knowledge' or 'from memory'.
        Contract (DEC-019): using Claude's training knowledge of FIDIC is
        reselling copyrighted content through an AI intermediary."""
        prompt = build_system_prompt("")
        lower = prompt.lower()

        forbidden = [
            "fidic silver book knowledge",
            "calculate deadlines from memory",
            "calculate from memory",
            "from memory",
            "you are the specialist",
            "based on fidic silver book",
            "using standard fidic",
            "standard fidic silver book",
        ]
        for phrase in forbidden:
            assert phrase not in lower, f"Forbidden phrase found in prompt: '{phrase}'"

    def test_prompt_contains_knowledge_boundary(self):
        """Prompt must contain the critical knowledge boundary phrases.
        Contract (DEC-019): Claude must be told it has no FIDIC knowledge."""
        prompt = build_system_prompt("")
        lower = prompt.lower()

        required = [
            "never read a fidic book",
            "search results",
            "cannot answer",
            "copyrighted",
        ]
        for phrase in required:
            assert phrase in lower, f"Required phrase missing from prompt: '{phrase}'"

    def test_error_handling_does_not_fall_back_to_knowledge(self):
        """Error handling must NOT tell Claude to use its own knowledge.
        Contract: old prompt said 'Provide classification based on FIDIC
        Silver Book knowledge' — this must be gone."""
        prompt = build_system_prompt("")
        assert "Silver Book knowledge" not in prompt
        assert "from memory" not in prompt

    def test_no_pure_fidic_exception(self):
        """There must be no 'pure FIDIC procedural advice' exception.
        Contract: the old prompt exempted 'pure FIDIC procedural advice
        that doesn't involve project-specific data'. This loophole
        allowed ungrounded answers."""
        prompt = build_system_prompt("")
        assert "pure FIDIC" not in prompt


# =============================================================
# Multi-tenant: no hardcoded project data
# =============================================================

class TestMultiTenant:
    """Tests for absence of hardcoded project-specific data in the prompt."""

    def test_no_hardcoded_project_names(self):
        """system_prompt.yaml must NOT contain any project-specific names.
        Contract: multi-tenant — project data comes from contract_context,
        not from the prompt source code."""
        prompt = build_system_prompt("")  # Empty context

        forbidden_names = [
            "FEC Popovich", "SPP AD", "HRS AD", "KelD",
            "ESO EAD", "UPI XIII", "UPI XV", "UPI XII",
            "Solar Park Development", "Popovich",
        ]
        for name in forbidden_names:
            assert name not in prompt, f"Hardcoded project name found: '{name}'"

    def test_contract_context_is_injected(self):
        """When contract_context is provided, it appears in the prompt.
        Contract: tenant-specific data must be injectable at runtime."""
        context = "PROJECT: Test Solar Farm\nPARTIES: Acme Corp ↔ Builder LLC"
        prompt = build_system_prompt(context)
        assert "Test Solar Farm" in prompt
        assert "Acme Corp" in prompt

    def test_empty_context_produces_fallback_message(self):
        """Empty contract_context must produce a clear fallback message.
        Contract: agent must know it has no project context and work
        solely from search results."""
        prompt = build_system_prompt("")
        assert "No project-specific context loaded" in prompt


# =============================================================
# Local development context
# =============================================================

class TestLocalContext:
    """Tests for local_context.yaml loading."""

    def test_local_context_loads(self):
        """local_context.yaml must load and return a non-empty string.
        Contract: local dev needs project context for testing."""
        context = load_local_context()
        assert isinstance(context, str)
        assert len(context) > 0

    def test_local_context_contains_project_data(self):
        """Local context must contain the FEC Popovich project data.
        Contract: this is the dev/test project context that was
        previously hardcoded in system_prompt.py."""
        context = load_local_context()
        assert "FEC Popovich" in context
        assert "SPP AD" in context
        assert "HRS AD" in context

    def test_local_context_injected_into_prompt(self):
        """When local context is loaded and injected, project data
        appears in the assembled prompt."""
        context = load_local_context()
        prompt = build_system_prompt(context)
        assert "FEC Popovich" in prompt
        assert "SPP AD" in prompt


# =============================================================
# No PII in system prompt (whitepaper #78)
# =============================================================

class TestNoPII:
    """Tests for absence of PII in system_prompt.yaml."""

    def test_no_email_addresses(self):
        """Prompt must not contain email addresses.
        Contract (whitepaper #78): no PII in system prompt."""
        prompt = build_system_prompt("")
        emails = re.findall(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+", prompt)
        assert len(emails) == 0, f"Email addresses found in prompt: {emails}"

    def test_no_phone_numbers(self):
        """Prompt must not contain phone numbers.
        Contract (whitepaper #78): no PII in system prompt."""
        prompt = build_system_prompt("")
        # Match common phone patterns: +359..., 0888..., (02) 123-4567
        phones = re.findall(r"(?:\+\d{1,3}[-.\s]?)?\(?\d{2,4}\)?[-.\s]?\d{3,4}[-.\s]?\d{3,4}", prompt)
        # Filter out version numbers and dates (false positives)
        real_phones = [p for p in phones if len(p) >= 10]
        assert len(real_phones) == 0, f"Phone numbers found in prompt: {real_phones}"

    def test_no_personal_names_in_yaml(self):
        """system_prompt.yaml must not contain personal names.
        Contract (whitepaper #78): only role titles, not individual names.
        Note: local_context.yaml MAY contain company names (SPP AD, etc.)
        but those are legal entities, not personal PII."""
        prompt = build_system_prompt("")  # Empty context — only YAML content
        # These would be PII violations if they appeared in the YAML itself
        # (company names in contract_context are fine — they're tenant data)
        assert "Valentin" not in prompt
        assert "Dodov" not in prompt


# =============================================================
# Runtime variables
# =============================================================

class TestRuntimeVariables:
    """Tests for date and version injection into the prompt."""

    def test_prompt_contains_date(self):
        """Prompt must contain today's date for deadline calculations.
        Contract: the agent needs to know 'today' to compute remaining days."""
        from fidic_agent.config import today_iso, today_bg
        prompt = build_system_prompt("")
        assert today_iso() in prompt
        assert today_bg() in prompt

    def test_prompt_contains_version(self):
        """Prompt must contain its own version for audit trail.
        Contract (whitepaper #77): every response should be traceable
        to a specific prompt version."""
        prompt = build_system_prompt("")
        assert PROMPT_VERSION in prompt
