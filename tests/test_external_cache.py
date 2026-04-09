"""
Tests for contract_agent/data/external/cache.py — DynamoDB-backed
external search cache with HMAC integrity.

Covers DEC-042 (HMAC scope, fail-closed mismatch) and DEC-045
(tenant-scoped SHA-256 cache keys, normalization rules).

Run from project root:
    python -m pytest tests/test_external_cache.py -v
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from datetime import datetime, timezone, timedelta

import boto3
import pytest
from moto import mock_aws

from contract_agent.data.external.cache import (
    ExternalCacheStore,
    build_cache_key,
    normalise_query,
)

TABLE_NAME = "governium-test-tenant-data"
_TEST_HMAC_KEY = secrets.token_bytes(32)


@pytest.fixture
def aws_mock():
    with mock_aws():
        yield


@pytest.fixture
def dynamodb(aws_mock):
    resource = boto3.resource("dynamodb", region_name="eu-central-1")
    resource.create_table(
        TableName=TABLE_NAME,
        KeySchema=[
            {"AttributeName": "PK", "KeyType": "HASH"},
            {"AttributeName": "SK", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "PK", "AttributeType": "S"},
            {"AttributeName": "SK", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    return resource


@pytest.fixture
def cache(dynamodb):
    return ExternalCacheStore(TABLE_NAME, dynamodb_resource=dynamodb)


# =============================================================
# DEC-045 — cache key derivation
# =============================================================


class TestCacheKeyDerivation:
    """DEC-045 — SHA-256 cache key derivation + tenant scoping."""

    def test_same_inputs_produce_same_key(self):
        k1 = build_cache_key("tenant_a", "uk_caselaw", "time bar", "en")
        k2 = build_cache_key("tenant_a", "uk_caselaw", "time bar", "en")
        assert k1 == k2

    def test_different_tenants_produce_different_keys(self):
        """DEC-045 defense-in-depth: tenant_id is in the hash preimage
        so two tenants asking the IDENTICAL question produce DIFFERENT
        cache keys. This protects against refactors that reuse the
        cache key as a bare lookup outside the per-tenant partition."""
        k_a = build_cache_key("tenant_A", "uk_caselaw", "time bar clause", "en")
        k_b = build_cache_key("tenant_B", "uk_caselaw", "time bar clause", "en")
        assert k_a != k_b

    def test_different_providers_produce_different_keys(self):
        k1 = build_cache_key("tenant_a", "uk_caselaw", "time bar", "en")
        k2 = build_cache_key("tenant_a", "eurlex", "time bar", "en")
        assert k1 != k2

    def test_key_is_sha256_hex(self):
        k = build_cache_key("tenant_a", "uk_caselaw", "time bar", "en")
        assert len(k) == 64
        assert all(c in "0123456789abcdef" for c in k)

    def test_normalisation_collapses_whitespace(self):
        k1 = build_cache_key("t", "p", "  time  bar  ", "en")
        k2 = build_cache_key("t", "p", "time bar", "en")
        assert k1 == k2

    def test_normalisation_lowercases(self):
        k1 = build_cache_key("t", "p", "Time Bar", "en")
        k2 = build_cache_key("t", "p", "time bar", "en")
        assert k1 == k2

    def test_normalisation_preserves_inword_punctuation(self):
        """Legal citations like 'time-bar' carry semantic meaning — do
        NOT strip in-word punctuation."""
        n = normalise_query("time-bar")
        assert "-" in n


class TestSeparatorInjectionDefense:
    """P1-13 audit fix — DEC-045 preimage must not allow separator-
    injection collisions. Length-prefixing each segment makes the
    encoding unambiguous. Today tenant_ids are Cognito UUIDs so the
    attack is not practical in production, but the invariant was
    undefended."""

    def test_separator_injection_does_not_collide(self):
        k1 = build_cache_key("a|b", "c", "q", "en")
        k2 = build_cache_key("a", "b|c", "q", "en")
        k3 = build_cache_key("a", "b", "c|q", "en")
        # All three must produce DIFFERENT hashes.
        assert k1 != k2
        assert k2 != k3
        assert k1 != k3

    def test_cache_key_golden_value(self):
        """Lock the preimage format so accidental changes are caught.
        The format is ``{len}:{value}`` per segment concatenated."""
        import hashlib
        key = build_cache_key("t", "p", "q", "en")
        expected_preimage = "1:t1:p1:q2:en"
        expected = hashlib.sha256(
            expected_preimage.encode("utf-8")
        ).hexdigest()
        assert key == expected

    def test_preimage_distinguishes_adjacent_segments(self):
        """Extra belt-and-braces: segments of different lengths
        that could otherwise pack differently don't collide."""
        # "ab" + "c" should NOT equal "a" + "bc"
        k1 = build_cache_key("ab", "c", "q", "en")
        k2 = build_cache_key("a", "bc", "q", "en")
        assert k1 != k2


# =============================================================
# DEC-042 — HMAC integrity
# =============================================================


class TestCacheHmacIntegrity:
    """DEC-042 — HMAC signing on write, verification on read,
    fail-closed on mismatch."""

    def test_put_then_get_verifies(self, cache):
        cache.put(
            tenant_id="t1",
            cache_key="abc",
            provider_name="uk_caselaw",
            results=[{"title": "case A", "citation": "[2014] EWHC 1"}],
            hmac_key=_TEST_HMAC_KEY,
            hmac_key_version="v1",
            ttl_days=14,
        )
        loaded = cache.get("t1", "abc", _TEST_HMAC_KEY)
        assert loaded is not None
        assert len(loaded) == 1
        assert loaded[0]["title"] == "case A"

    def test_get_with_wrong_key_returns_none(self, cache):
        """HMAC mismatch → cache miss, re-fetch path."""
        cache.put(
            tenant_id="t1", cache_key="abc",
            provider_name="uk_caselaw",
            results=[{"title": "x"}],
            hmac_key=_TEST_HMAC_KEY,
            hmac_key_version="v1",
            ttl_days=14,
        )
        bogus = secrets.token_bytes(32)
        assert cache.get("t1", "abc", bogus) is None

    def test_missing_entry_returns_none(self, cache):
        assert cache.get("t1", "does-not-exist", _TEST_HMAC_KEY) is None

    def test_tampered_results_fail_hmac(self, cache, dynamodb):
        """Writing a good entry, then tampering with the stored results
        string directly, then re-reading must fail HMAC verification
        and return None (miss)."""
        cache.put(
            tenant_id="t1", cache_key="abc",
            provider_name="uk_caselaw",
            results=[{"title": "real"}],
            hmac_key=_TEST_HMAC_KEY,
            hmac_key_version="v1",
            ttl_days=14,
        )
        # Tamper: overwrite the results string WITHOUT updating the HMAC.
        table = dynamodb.Table(TABLE_NAME)
        table.update_item(
            Key={"PK": "TENANT#t1", "SK": "EXTCACHE#abc"},
            UpdateExpression="SET results = :r",
            ExpressionAttributeValues={":r": json.dumps([{"title": "tampered"}])},
        )
        assert cache.get("t1", "abc", _TEST_HMAC_KEY) is None

    def test_put_stores_ttl_14_days(self, cache, dynamodb):
        before = datetime.now(timezone.utc)
        cache.put(
            tenant_id="t1", cache_key="abc",
            provider_name="p",
            results=[], hmac_key=_TEST_HMAC_KEY,
            hmac_key_version="v1", ttl_days=14,
        )
        table = dynamodb.Table(TABLE_NAME)
        item = table.get_item(
            Key={"PK": "TENANT#t1", "SK": "EXTCACHE#abc"}
        )["Item"]
        ttl = int(item["ttl"])
        expected_min = int((before + timedelta(days=13, hours=23)).timestamp())
        expected_max = int((before + timedelta(days=14, hours=1)).timestamp())
        assert expected_min <= ttl <= expected_max


# =============================================================
# Flush admin capability (D-C-perf-A)
# =============================================================


class TestCacheFlush:
    def test_flush_tenant_removes_all_extcache_items(self, cache):
        for i in range(3):
            cache.put(
                tenant_id="t1", cache_key=f"k{i}",
                provider_name="p",
                results=[{"i": i}],
                hmac_key=_TEST_HMAC_KEY,
                hmac_key_version="v1", ttl_days=14,
            )
        deleted = cache.flush_tenant("t1")
        assert deleted == 3
        # Follow-up reads return None.
        assert cache.get("t1", "k0", _TEST_HMAC_KEY) is None
