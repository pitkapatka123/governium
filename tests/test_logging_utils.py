"""Tests for ``contract_agent.logging_utils.hash_filename``.

Cycle 2 Stage 3 Sec M01: the filename-hashing helper is now shared across
``pii.py``, ``pii_llm.py``, ``ingest.py``, and ``handler.py`` so every log
site produces the same PII-safe surrogate. These tests lock the helper's
deterministic and stable behaviour so a refactor of the helper cannot
silently break the contract that existing tests in ``test_pii_llm.py``
(``TestSkipLogFilenameIsHashed``) rely on.
"""

import hashlib

import pytest


class TestHashFilenameDeterministic:
    """Same input MUST produce the same hash. Operators rely on this to
    correlate log events for a single ingestion across multiple log
    lines."""

    def test_same_input_produces_same_hash(self):
        from contract_agent.logging_utils import hash_filename

        filename = "Acme_Corp_CEO_John_Doe_Contract_2026.pdf"
        h1 = hash_filename(filename)
        h2 = hash_filename(filename)
        assert h1 == h2
        # Not empty — non-empty input must produce non-empty output
        assert h1

    def test_hash_matches_first_16_hex_of_sha256(self):
        """Contract: the surrogate is the first 16 hex chars of
        SHA-256(filename.encode("utf-8")). If this ever changes, existing
        tests in TestSkipLogFilenameIsHashed will break loudly."""
        from contract_agent.logging_utils import hash_filename

        filename = "contract_party_name_2026.pdf"
        expected = hashlib.sha256(
            filename.encode("utf-8")
        ).hexdigest()[:16]
        assert hash_filename(filename) == expected


class TestHashFilenameEmptyInput:
    """Empty input must not crash (a missing filename field should not
    raise — it should log a stable empty surrogate)."""

    def test_empty_string_returns_empty_string(self):
        from contract_agent.logging_utils import hash_filename

        assert hash_filename("") == ""


class TestHashFilenameDifferentInputsDifferentHashes:
    """Different filenames MUST produce different hashes in the common
    case. A full SHA-256 collision is out of reach; this test catches a
    regression where the helper returns a constant or truncates in a
    way that destroys uniqueness."""

    def test_distinct_filenames_produce_distinct_hashes(self):
        from contract_agent.logging_utils import hash_filename

        hashes = {
            hash_filename(f"file_{i}_2026.pdf") for i in range(32)
        }
        # All 32 inputs must produce 32 unique hashes
        assert len(hashes) == 32

    def test_similar_filenames_produce_distinct_hashes(self):
        """Single-char difference must produce a distinct hash (avalanche
        property of SHA-256; this test guards against a regression where
        someone replaces sha256 with a weak hash)."""
        from contract_agent.logging_utils import hash_filename

        assert hash_filename("contract_A.pdf") != hash_filename(
            "contract_B.pdf"
        )


class TestHashFilenameHexLength:
    """Default prefix length is 16 hex characters (64 bits of collision
    resistance — sufficient per-ingestion correlation)."""

    def test_default_hex_length_is_16(self):
        from contract_agent.logging_utils import hash_filename

        h = hash_filename("some_name.pdf")
        assert len(h) == 16
        # Hex only
        assert all(c in "0123456789abcdef" for c in h)

    def test_custom_prefix_length_respected(self):
        """Caller can override prefix_length to shrink/expand the
        surrogate. Default is 16 but the helper must honour explicit
        values."""
        from contract_agent.logging_utils import hash_filename

        assert len(hash_filename("x.pdf", prefix_length=8)) == 8
        assert len(hash_filename("x.pdf", prefix_length=32)) == 32
        # Full SHA-256 hex digest
        assert len(hash_filename("x.pdf", prefix_length=64)) == 64


class TestHashFilenameBackwardCompatAlias:
    """pii_llm._hash_filename is a thin alias for logging_utils.hash_filename
    preserved for existing callers in that module. This test locks the
    alias so a refactor of pii_llm cannot silently rename it away."""

    def test_legacy_alias_returns_same_value_as_shared_helper(self):
        from contract_agent.data.pii_llm import _hash_filename
        from contract_agent.logging_utils import hash_filename

        for name in ["", "contract.pdf", "a" * 200, "имя.pdf"]:
            assert _hash_filename(name) == hash_filename(name)
