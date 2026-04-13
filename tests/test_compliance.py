"""
Tests for EU AI Act Art.50 Output Decorator and audit-trail HMAC.

Run from project root:
    python -m pytest tests/test_compliance.py -v

What these tests verify:
    - Every AI response carries the required ai_disclosure block
    - All mandatory fields are present and correctly typed
    - Timestamps are UTC (Art.50 requires traceable generation time)
    - Original content passes through unmodified
    - Audit records contain a keyed HMAC (compliance #8, #83) — NOT
      a plain SHA-256 — and a hmac_key_version for rotation support
    - verify_audit_record() detects tampered content, tampered HMAC,
      and unknown key versions
    - get_audit_hmac_key() fails closed in both runtime modes
    - Edge cases: empty content, unicode/Bulgarian text, long content
"""

import hashlib
import hmac as hmac_mod
import importlib
import json
import os
import secrets
from unittest.mock import MagicMock, patch

import pytest

import contract_agent.compliance as compliance
import contract_agent.config as cfg
from contract_agent.compliance import (
    build_audit_record,
    decorate_output,
    verify_audit_record,
)


# === Shared HMAC key fixture ===
#
# build_audit_record() now calls get_audit_hmac_key() under the hood.
# Without a fixture, every existing test would fail because no env
# var is set. This autouse fixture installs a known 32-byte key for
# the duration of every test in this module and clears the cache
# before/after so test order does not matter.

_TEST_HMAC_KEY = secrets.token_bytes(32)


@pytest.fixture(autouse=True)
def _install_test_hmac_key(monkeypatch):
    monkeypatch.setattr(cfg, "_cached_audit_hmac_key", None)
    monkeypatch.setattr(cfg, "get_audit_hmac_key", lambda: _TEST_HMAC_KEY)
    monkeypatch.setattr(
        cfg, "get_audit_hmac_key_for_version",
        lambda version: _TEST_HMAC_KEY if version == cfg.AUDIT_HMAC_KEY_VERSION
        else (_ for _ in ()).throw(RuntimeError(f"unknown version {version}"))
    )
    yield
    monkeypatch.setattr(cfg, "_cached_audit_hmac_key", None)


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

def test_audit_record_has_hmac():
    """Audit must include content HMAC for tamper detection (compliance #83)."""
    record = build_audit_record("Test content")
    assert "content_hmac" in record
    assert len(record["content_hmac"]) == 64  # full HMAC-SHA-256 hex


def test_audit_record_has_model():
    """Audit must log which model generated the content."""
    record = build_audit_record("Test")
    assert "model" in record
    assert len(record["model"]) > 0


def test_audit_record_has_timestamp():
    """Audit must have UTC timestamp."""
    record = build_audit_record("Test")
    assert "+00:00" in record["generated_at"] or record["generated_at"].endswith("Z")


def test_audit_hmac_deterministic():
    """Same content + same key must produce same HMAC (for verification)."""
    r1 = build_audit_record("Identical content")
    r2 = build_audit_record("Identical content")
    assert r1["content_hmac"] == r2["content_hmac"]


def test_audit_hmac_differs_for_different_content():
    """Different content must produce different HMACs."""
    r1 = build_audit_record("Content A")
    r2 = build_audit_record("Content B")
    assert r1["content_hmac"] != r2["content_hmac"]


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
    assert "content_hmac" in record
    assert "hmac_key_version" in record
    assert "model" in record
    assert "generated_at" in record
    assert record["content_length"] == len("Response text")


def test_audit_record_field_count_is_ten():
    """The compliance doc claims a 10-field audit record. Enforce it.
    Adding/removing fields silently would drift code from the doc."""
    record = build_audit_record("Test")
    assert len(record.keys()) == 10
    expected = {
        "model", "generated_at", "standard", "content_length",
        "content_hmac", "hmac_key_version", "session_id",
        "prompt_version", "tier", "tools_called",
    }
    assert set(record.keys()) == expected


# =============================================================
# HMAC audit-trail tests (compliance #8, #83)
# =============================================================

class TestHmacAuditTrail:
    """
    Tests for the keyed-HMAC audit trail (compliance #8, #83).

    Background: plain SHA-256 only proves content integrity to anyone who
    has the content. An attacker who modifies an audit record can recompute
    the hash and tampering becomes undetectable. Switching to HMAC with a
    server-side secret means only the legitimate Lambda can produce a valid
    value, so tampering is cryptographically detectable.
    """

    def test_audit_record_has_hmac_key_version_field(self):
        """The record must record which key version signed it.
        Contract: enables future key rotation — verifier can fetch the
        matching historical key."""
        record = build_audit_record("Test content")
        assert "hmac_key_version" in record
        assert record["hmac_key_version"] == cfg.AUDIT_HMAC_KEY_VERSION

    def test_audit_record_uses_hmac_not_plain_sha256(self):
        """The content_hmac field must equal HMAC(key, content), and must
        NOT equal plain SHA-256(content). This is the regression guard
        against the original compliance gap."""
        content = "Some legal output that must be tamper-evident."
        record = build_audit_record(content)

        expected_hmac = hmac_mod.new(
            _TEST_HMAC_KEY, content.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        plain_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()

        assert record["content_hmac"] == expected_hmac
        assert record["content_hmac"] != plain_sha256, (
            "Audit record is producing a plain SHA-256 — the HMAC key is "
            "not actually being used. Compliance #83 regression."
        )

    def test_verify_audit_record_accepts_genuine(self):
        """A genuine record + its original content must verify True."""
        content = "Original content to verify."
        record = build_audit_record(content)
        assert verify_audit_record(record, content) is True

    def test_verify_audit_record_rejects_tampered_content(self):
        """If the content is modified, verification must fail."""
        content = "Original content."
        record = build_audit_record(content)
        tampered_content = "Original content!"  # one extra character
        assert verify_audit_record(record, tampered_content) is False

    def test_verify_audit_record_rejects_tampered_hmac(self):
        """If the stored hmac field is modified, verification must fail."""
        content = "Original content."
        record = build_audit_record(content)
        # Flip the first hex character
        first = record["content_hmac"][0]
        flipped = "0" if first != "0" else "1"
        record["content_hmac"] = flipped + record["content_hmac"][1:]
        assert verify_audit_record(record, content) is False

    def test_verify_audit_record_rejects_wrong_key_version(self):
        """If the record claims a key version we cannot fetch, verify
        must return False (not raise). The verifier's contract is to
        give a clean True/False answer for the common cases."""
        record = build_audit_record("Test")
        record["hmac_key_version"] = "v999"
        assert verify_audit_record(record, "Test") is False

    def test_verify_audit_record_rejects_missing_fields(self):
        """A record missing content_hmac or hmac_key_version is unverifiable."""
        record = build_audit_record("Test")
        del record["content_hmac"]
        assert verify_audit_record(record, "Test") is False

        record2 = build_audit_record("Test")
        del record2["hmac_key_version"]
        assert verify_audit_record(record2, "Test") is False

    def test_verify_uses_constant_time_comparison(self):
        """Sanity check: verify_audit_record must route through
        hmac.compare_digest, not == (timing-attack defense)."""
        # We can't directly observe constant-time behavior in a unit test,
        # but we can verify the function is wired through hmac.compare_digest
        # by patching it and asserting it was called.
        content = "abc"
        record = build_audit_record(content)
        with patch("contract_agent.compliance.hmac.compare_digest",
                   wraps=hmac_mod.compare_digest) as spy:
            verify_audit_record(record, content)
            assert spy.called, "verify_audit_record must use hmac.compare_digest"


# =============================================================
# get_audit_hmac_key — fail-closed behavior (DEC-020)
# =============================================================
#
# These tests bypass the autouse fixture by reloading config so the
# real (un-monkeypatched) get_audit_hmac_key code runs.

class TestGetAuditHmacKey:
    """Tests for get_audit_hmac_key fail-closed behavior in both modes."""

    def _reloaded_cfg(self, **env_overrides):
        """
        Return a context manager that yields a freshly-reloaded config
        module under a clean, controlled environment. Restores cfg on
        exit so other tests are unaffected.
        """
        from contextlib import contextmanager

        @contextmanager
        def _ctx():
            clean_env = {k: v for k, v in os.environ.items()}
            for key in ["RUNTIME", "ENVIRONMENT", "AUDIT_HMAC_KEY"]:
                clean_env.pop(key, None)
            clean_env.update(env_overrides)
            with patch.dict(os.environ, clean_env, clear=True):
                importlib.reload(cfg)
                cfg._cached_audit_hmac_key = None
                try:
                    yield cfg
                finally:
                    cfg._cached_audit_hmac_key = None
            # Restore cfg from the real environment so subsequent tests
            # see a normal module state.
            importlib.reload(cfg)

        return _ctx()

    def test_get_audit_hmac_key_local_mode_fails_closed_on_missing_env(self):
        """Local mode + missing AUDIT_HMAC_KEY must raise RuntimeError.
        Contract (DEC-020): no auto-generation. A silent random key would
        produce records that no future verifier could check."""
        with self._reloaded_cfg(RUNTIME="local") as fresh_cfg:
            with pytest.raises(RuntimeError, match="AUDIT_HMAC_KEY not set"):
                fresh_cfg.get_audit_hmac_key()

    def test_get_audit_hmac_key_local_mode_reads_env(self):
        """Local mode + valid AUDIT_HMAC_KEY env var returns the decoded bytes."""
        import base64
        key_bytes = secrets.token_bytes(32)
        encoded = base64.b64encode(key_bytes).decode()
        with self._reloaded_cfg(RUNTIME="local", AUDIT_HMAC_KEY=encoded) as fresh_cfg:
            result = fresh_cfg.get_audit_hmac_key()
            assert result == key_bytes
            assert isinstance(result, bytes)

    def test_get_audit_hmac_key_local_mode_rejects_bad_base64(self):
        """An invalid base64 value must raise RuntimeError, not return garbage."""
        with self._reloaded_cfg(
            RUNTIME="local", AUDIT_HMAC_KEY="!!! not base64 !!!"
        ) as fresh_cfg:
            with pytest.raises(RuntimeError, match="not valid base64"):
                fresh_cfg.get_audit_hmac_key()

    def test_get_audit_hmac_key_lambda_mode_fail_closed_on_sm_failure(self):
        """Lambda mode + Secrets Manager failure must raise RuntimeError.
        Contract (DEC-020): never fall back to env var, never silently
        proceed without a real key."""
        with self._reloaded_cfg(RUNTIME="lambda", ENVIRONMENT="dev") as fresh_cfg:
            mock_client = MagicMock()
            mock_client.get_secret_value.side_effect = Exception("AccessDeniedException")
            with patch("boto3.client", return_value=mock_client):
                with pytest.raises(RuntimeError, match="Failed to fetch audit HMAC key"):
                    fresh_cfg.get_audit_hmac_key()

    def test_get_audit_hmac_key_lambda_mode_fetches_from_sm(self):
        """Lambda mode + valid Secrets Manager response returns decoded bytes."""
        import base64
        key_bytes = secrets.token_bytes(32)
        encoded = base64.b64encode(key_bytes).decode()

        with self._reloaded_cfg(RUNTIME="lambda", ENVIRONMENT="dev") as fresh_cfg:
            mock_client = MagicMock()
            mock_client.get_secret_value.return_value = {
                "SecretString": json.dumps({"key": encoded})
            }
            with patch("boto3.client", return_value=mock_client):
                result = fresh_cfg.get_audit_hmac_key()

            assert result == key_bytes
            mock_client.get_secret_value.assert_called_once_with(
                SecretId=f"governium-dev/audit-hmac-key/{fresh_cfg.AUDIT_HMAC_KEY_VERSION}"
            )

    def test_get_audit_hmac_key_lambda_mode_caches(self):
        """Lambda mode caches the key after first fetch (cold-start optimization)."""
        import base64
        key_bytes = secrets.token_bytes(32)
        encoded = base64.b64encode(key_bytes).decode()

        with self._reloaded_cfg(RUNTIME="lambda", ENVIRONMENT="dev") as fresh_cfg:
            mock_client = MagicMock()
            mock_client.get_secret_value.return_value = {
                "SecretString": json.dumps({"key": encoded})
            }
            with patch("boto3.client", return_value=mock_client):
                k1 = fresh_cfg.get_audit_hmac_key()
                k2 = fresh_cfg.get_audit_hmac_key()

            assert k1 == k2 == key_bytes
            assert mock_client.get_secret_value.call_count == 1

    def test_get_audit_hmac_key_for_version_lambda_mode(self):
        """get_audit_hmac_key_for_version fetches the requested version,
        not the active version, and does NOT use the cache."""
        import base64
        v1_bytes = secrets.token_bytes(32)
        v2_bytes = secrets.token_bytes(32)

        with self._reloaded_cfg(RUNTIME="lambda", ENVIRONMENT="dev") as fresh_cfg:
            def fake_get_secret(SecretId):
                if SecretId.endswith("/v1"):
                    return {"SecretString": json.dumps(
                        {"key": base64.b64encode(v1_bytes).decode()})}
                if SecretId.endswith("/v2"):
                    return {"SecretString": json.dumps(
                        {"key": base64.b64encode(v2_bytes).decode()})}
                raise Exception(f"unknown secret {SecretId}")

            mock_client = MagicMock()
            mock_client.get_secret_value.side_effect = fake_get_secret

            with patch("boto3.client", return_value=mock_client):
                assert fresh_cfg.get_audit_hmac_key_for_version("v1") == v1_bytes
                assert fresh_cfg.get_audit_hmac_key_for_version("v2") == v2_bytes

            # Each version was fetched (no cache shared between versions).
            assert mock_client.get_secret_value.call_count == 2


# =============================================================
# Killswitch model-id resolution (ADR #15 — F01 from audit)
# =============================================================
#
# Under LLM_PROVIDER=anthropic the disclosure stamp and audit record
# must report the Anthropic SDK model name (claude-opus-4-6), not the
# Bedrock inference profile ID (eu.anthropic.claude-opus-4-6-v1). The
# whole point of the audit record is to truthfully label which model
# produced which output — if the killswitch ever gets flipped in an
# incident, the records written during that window must not lie.


class TestKillswitchModelIdResolution:
    """F01 from Bedrock audit — model-id per-provider resolution."""

    def test_decorate_output_model_reflects_bedrock_provider(self, monkeypatch):
        """decorate_output().ai_disclosure.model is the Bedrock profile ID
        when LLM_PROVIDER=bedrock (default path)."""
        monkeypatch.setattr(cfg, "LLM_PROVIDER", "bedrock")
        result = decorate_output("Test")
        assert result["ai_disclosure"]["model"] == "eu.anthropic.claude-opus-4-6-v1"

    def test_decorate_output_model_reflects_anthropic_killswitch(self, monkeypatch):
        """decorate_output().ai_disclosure.model is the Anthropic SDK model
        name when LLM_PROVIDER=anthropic (killswitch path). The stamp must
        NOT carry the Bedrock profile ID under the killswitch — that would
        be a doc-vs-reality lie exactly when the killswitch is exercised."""
        monkeypatch.setattr(cfg, "LLM_PROVIDER", "anthropic")
        result = decorate_output("Test")
        assert result["ai_disclosure"]["model"] == "claude-opus-4-6"
        assert "eu.anthropic" not in result["ai_disclosure"]["model"]

    def test_build_audit_record_model_reflects_bedrock_provider(self, monkeypatch):
        """build_audit_record().model is the Bedrock profile ID under default
        LLM_PROVIDER=bedrock."""
        monkeypatch.setattr(cfg, "LLM_PROVIDER", "bedrock")
        record = build_audit_record("Test")
        assert record["model"] == "eu.anthropic.claude-opus-4-6-v1"

    def test_build_audit_record_model_reflects_anthropic_killswitch(self, monkeypatch):
        """build_audit_record().model is the Anthropic SDK model name under
        LLM_PROVIDER=anthropic. Compliance-critical: the audit record is the
        artefact a regulator would inspect after an incident, so it must
        accurately identify which provider produced the content."""
        monkeypatch.setattr(cfg, "LLM_PROVIDER", "anthropic")
        record = build_audit_record("Test")
        assert record["model"] == "claude-opus-4-6"
        assert "eu.anthropic" not in record["model"]

    def test_disclaimer_stamp_reflects_anthropic_killswitch(self, monkeypatch):
        """agent._stamp_disclaimer() must also resolve the model per-provider.
        This is the user-facing Art.50 disclosure string, not just the audit
        record — it appears on every generated response. Under the killswitch
        it must show claude-opus-4-6, not the Bedrock profile ID."""
        from contract_agent.agent import _stamp_disclaimer

        monkeypatch.setattr(cfg, "LLM_PROVIDER", "anthropic")
        stamped = _stamp_disclaimer("some draft text")
        assert "claude-opus-4-6" in stamped
        assert "eu.anthropic.claude-opus-4-6-v1" not in stamped

    def test_disclaimer_stamp_reflects_bedrock_default(self, monkeypatch):
        """Under the default LLM_PROVIDER=bedrock the stamp shows the Bedrock
        inference profile ID, which is the accurate label for the active
        production path."""
        from contract_agent.agent import _stamp_disclaimer

        monkeypatch.setattr(cfg, "LLM_PROVIDER", "bedrock")
        stamped = _stamp_disclaimer("some draft text")
        assert "eu.anthropic.claude-opus-4-6-v1" in stamped
