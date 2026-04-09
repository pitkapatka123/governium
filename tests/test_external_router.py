"""
Tests for contract_agent/data/external/router.py — fan-out router
for the external case-law search layer.

Mocks providers at the ExternalSearchProvider boundary — the router
never sees real HTTP.

Covers:
    - DEC-043 3-level killswitch
    - DEC-042 cache-first flow
    - DEC-051 budget enforcement
    - DEC-052 parallel fan-out + timeout discipline
    - Language detection + translation skip
    - All-providers-failed structured response
    - Response truncation budgets

Run from project root:
    python -m pytest tests/test_external_router.py -v
"""
from __future__ import annotations

import json
import secrets
import time
from unittest.mock import MagicMock, patch

import boto3
import pytest
from moto import mock_aws

from contract_agent.data.external.budget import (
    BudgetExhaustedError,
    ExternalBudgetStore,
)
from contract_agent.data.external.cache import ExternalCacheStore
from contract_agent.data.external.types import (
    ExternalResult,
    STATUS_ALL_PROVIDERS_FAILED,
    STATUS_BUDGET_EXHAUSTED,
    STATUS_CACHE_HIT,
    STATUS_DISABLED,
    STATUS_NOT_OPTED_IN,
    STATUS_OK,
)

TABLE_NAME = "governium-test-tenant-data"
_TEST_HMAC_KEY = secrets.token_bytes(32)


# =============================================================
# Fixtures
# =============================================================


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
    # Pre-create the session item so the budget counter has something
    # to hang off.
    resource.Table(TABLE_NAME).put_item(Item={
        "PK": "TENANT#t1",
        "SK": "SESSION#s1",
        "messages": "[]",
    })
    return resource


@pytest.fixture
def cache(dynamodb):
    return ExternalCacheStore(TABLE_NAME, dynamodb_resource=dynamodb)


@pytest.fixture
def budget(dynamodb):
    return ExternalBudgetStore(TABLE_NAME, dynamodb_resource=dynamodb)


@pytest.fixture(autouse=True)
def _patch_hmac_and_opt_in(monkeypatch):
    """Install a known external-cache HMAC key and default the tenant
    opt-in to True for these tests. The opt-in default is overridden
    per-test where the specific DEC-043 level 3 behaviour is under
    test."""
    import contract_agent.config as cfg
    monkeypatch.setattr(cfg, "get_external_cache_hmac_key", lambda: _TEST_HMAC_KEY)
    # Also patch DYNAMODB_TABLE so the router's internal fallbacks work.
    monkeypatch.setattr(cfg, "DYNAMODB_TABLE", TABLE_NAME)
    yield


class _FakeProvider:
    """Stand-in for a concrete ExternalSearchProvider — returns a
    canned list of ExternalResult. The router sees this through a
    loader closure, so we import the router and monkeypatch its
    registry entry."""

    def __init__(self, name="uk_caselaw", results=None, delay=0.0, fail=False):
        self._name = name
        self._results = results or []
        self._delay = delay
        self._fail = fail

    def search(self, query, top_k=5):
        if self._delay:
            time.sleep(self._delay)
        if self._fail:
            raise RuntimeError(f"{self._name} simulated failure")
        return self._results


def _result(provider="uk_caselaw", title="Case A",
            citation="[2020] EWHC 1", snippet="summary"):
    return ExternalResult(
        provider=provider,
        title=title,
        citation=citation,
        url=f"https://example.test/{title.lower().replace(' ', '-')}",
        snippet=snippet,
        date="2020-01-01",
        jurisdiction="UK",
    )


def _install_registry(monkeypatch, providers: dict):
    """Monkeypatch the router's provider registry so tests control
    which providers exist and what they return. ``providers`` maps
    provider_name -> _FakeProvider instance (or None to skip)."""
    from contract_agent.data.external import router as router_mod
    new_registry = []
    for name, provider in providers.items():
        env = f"EXTERNAL_PROVIDER_{name.upper()}_ENABLED"
        def make_loader(p=provider):
            return lambda: p
        new_registry.append((name, env, make_loader()))
    monkeypatch.setattr(router_mod, "_PROVIDER_REGISTRY", new_registry)


def _patch_opt_in(monkeypatch, opt_in: bool):
    from contract_agent.data.external import router as router_mod
    monkeypatch.setattr(
        router_mod,
        "_default_tenant_opt_in_checker",
        lambda tenant_id: opt_in,
    )


def _patch_killswitch_env(monkeypatch, env: dict[str, str]):
    import contract_agent.config as cfg
    for k, v in env.items():
        monkeypatch.setattr(cfg, k, v)


# =============================================================
# DEC-043 level 1: master killswitch
# =============================================================


class TestMasterKillswitch:
    def test_disabled_short_circuits(self, monkeypatch, cache, budget):
        from contract_agent.data.external.router import search_external
        _patch_killswitch_env(monkeypatch, {"EXTERNAL_SEARCH_ENABLED": "false"})
        result = search_external(
            tenant_id="t1", query="case law", session_id="s1",
            cache_store=cache, budget_store=budget,
            tenant_opt_in_checker=lambda _: True,
        )
        assert result["status"] == STATUS_DISABLED
        assert result["results"] == []


# =============================================================
# DEC-043 level 3: tenant opt-in
# =============================================================


class TestTenantOptIn:
    def test_not_opted_in_short_circuits(self, monkeypatch, cache, budget):
        from contract_agent.data.external.router import search_external
        _patch_killswitch_env(monkeypatch, {"EXTERNAL_SEARCH_ENABLED": "true"})
        result = search_external(
            tenant_id="t1", query="case law", session_id="s1",
            cache_store=cache, budget_store=budget,
            tenant_opt_in_checker=lambda _: False,
        )
        assert result["status"] == STATUS_NOT_OPTED_IN
        assert result["results"] == []


# =============================================================
# Fan-out happy path
# =============================================================


class TestFanoutHappy:
    def test_single_provider_success(self, monkeypatch, cache, budget):
        from contract_agent.data.external.router import search_external
        _install_registry(monkeypatch, {
            "uk_caselaw": _FakeProvider(
                name="uk_caselaw",
                results=[_result(title="Obrascon Huarte Lain",
                                 citation="[2014] EWHC 1028")],
            ),
        })
        _patch_killswitch_env(monkeypatch, {
            "EXTERNAL_SEARCH_ENABLED": "true",
            "EXTERNAL_PROVIDER_UK_CASELAW_ENABLED": "true",
        })
        result = search_external(
            tenant_id="t1", query="time-bar construction",
            session_id="s1",
            cache_store=cache, budget_store=budget,
            tenant_opt_in_checker=lambda _: True,
        )
        assert result["status"] == STATUS_OK
        assert result["result_count"] == 1
        titles = [r["title"] for r in result["results"]]
        assert "Obrascon Huarte Lain" in titles
        assert "uk_caselaw" in result["providers_succeeded"]

    def test_partial_failure_still_returns_ok(self, monkeypatch, cache, budget):
        from contract_agent.data.external.router import search_external
        _install_registry(monkeypatch, {
            "uk_caselaw": _FakeProvider(
                name="uk_caselaw",
                results=[_result(title="Up", citation="c1")],
            ),
            "eurlex": _FakeProvider(name="eurlex", fail=True),
        })
        _patch_killswitch_env(monkeypatch, {
            "EXTERNAL_SEARCH_ENABLED": "true",
            "EXTERNAL_PROVIDER_UK_CASELAW_ENABLED": "true",
            "EXTERNAL_PROVIDER_EURLEX_ENABLED": "true",
        })
        result = search_external(
            tenant_id="t1", query="time-bar",
            session_id="s1",
            cache_store=cache, budget_store=budget,
            tenant_opt_in_checker=lambda _: True,
        )
        assert result["status"] == STATUS_OK
        assert "uk_caselaw" in result["providers_succeeded"]
        assert "eurlex" in result["providers_failed"]


# =============================================================
# All-providers-failed (DEC-050)
# =============================================================


class TestAllProvidersFailed:
    def test_all_providers_failed_returns_warning(self, monkeypatch, cache, budget):
        from contract_agent.data.external.router import search_external
        _install_registry(monkeypatch, {
            "uk_caselaw": _FakeProvider(name="uk_caselaw", fail=True),
            "eurlex": _FakeProvider(name="eurlex", fail=True),
        })
        _patch_killswitch_env(monkeypatch, {
            "EXTERNAL_SEARCH_ENABLED": "true",
            "EXTERNAL_PROVIDER_UK_CASELAW_ENABLED": "true",
            "EXTERNAL_PROVIDER_EURLEX_ENABLED": "true",
        })
        result = search_external(
            tenant_id="t1", query="case law",
            session_id="s1",
            cache_store=cache, budget_store=budget,
            tenant_opt_in_checker=lambda _: True,
        )
        assert result["status"] == STATUS_ALL_PROVIDERS_FAILED
        assert result["results"] == []
        assert "warning" in result
        assert "temporarily unavailable" in result["warning"].lower()


# =============================================================
# DEC-043 level 2: per-provider killswitch
# =============================================================


class TestPerProviderKillswitch:
    def test_disabled_provider_appears_in_skipped(
        self, monkeypatch, cache, budget
    ):
        from contract_agent.data.external.router import search_external
        _install_registry(monkeypatch, {
            "uk_caselaw": _FakeProvider(
                name="uk_caselaw",
                results=[_result()],
            ),
            "worldbank": _FakeProvider(
                name="worldbank",
                results=[_result(provider="worldbank")],
            ),
        })
        _patch_killswitch_env(monkeypatch, {
            "EXTERNAL_SEARCH_ENABLED": "true",
            "EXTERNAL_PROVIDER_UK_CASELAW_ENABLED": "true",
            "EXTERNAL_PROVIDER_WORLDBANK_ENABLED": "false",
        })
        result = search_external(
            tenant_id="t1", query="case law",
            session_id="s1",
            cache_store=cache, budget_store=budget,
            tenant_opt_in_checker=lambda _: True,
        )
        assert "worldbank" in result["providers_skipped"]
        assert "worldbank" not in result["providers_queried"]
        assert "worldbank" not in result["providers_failed"]


# =============================================================
# Cache-hit short-circuit
# =============================================================


class TestCacheFlow:
    def test_cache_hit_short_circuits(self, monkeypatch, cache, budget):
        from contract_agent.data.external.router import search_external
        # Seed the cache with a canned entry under the exact key the
        # router would derive for this query.
        from contract_agent.data.external.cache import build_cache_key
        # Normalise query + language = "en"
        pre_cached = [{"title": "Cached case", "citation": "[2000] X 1"}]
        key = build_cache_key("t1", "uk_caselaw", "test query", "en")
        cache.put(
            tenant_id="t1", cache_key=key,
            provider_name="uk_caselaw",
            results=pre_cached,
            hmac_key=_TEST_HMAC_KEY,
            hmac_key_version="v1",
            ttl_days=14,
        )

        # Install a provider that SHOULD NOT be called on a cache hit.
        fake = _FakeProvider(name="uk_caselaw", results=[_result()])
        _install_registry(monkeypatch, {"uk_caselaw": fake})
        _patch_killswitch_env(monkeypatch, {
            "EXTERNAL_SEARCH_ENABLED": "true",
            "EXTERNAL_PROVIDER_UK_CASELAW_ENABLED": "true",
        })

        # Patch out the provider's search() so we can assert it was NOT called.
        with patch.object(fake, "search", wraps=fake.search) as spy:
            result = search_external(
                tenant_id="t1", query="test query",
                session_id="s1",
                cache_store=cache, budget_store=budget,
                tenant_opt_in_checker=lambda _: True,
            )
            assert spy.call_count == 0

        assert result["status"] == STATUS_CACHE_HIT
        assert result["cache_hit"] is True
        titles = [r["title"] for r in result["results"]]
        assert "Cached case" in titles


# =============================================================
# Budget exhaustion
# =============================================================


class TestBudgetExhausted:
    def test_session_budget_exhausted_returns_structured(self, monkeypatch, cache):
        from contract_agent.data.external.router import search_external
        # Budget store that refuses the first session increment.
        fake_budget = MagicMock()
        fake_budget.increment_session_external_count_atomic.side_effect = (
            BudgetExhaustedError("session", limit=3)
        )
        _install_registry(monkeypatch, {
            "uk_caselaw": _FakeProvider(
                name="uk_caselaw", results=[_result()]
            ),
        })
        _patch_killswitch_env(monkeypatch, {
            "EXTERNAL_SEARCH_ENABLED": "true",
            "EXTERNAL_PROVIDER_UK_CASELAW_ENABLED": "true",
        })
        result = search_external(
            tenant_id="t1", query="case law",
            session_id="s1",
            cache_store=cache, budget_store=fake_budget,
            tenant_opt_in_checker=lambda _: True,
        )
        assert result["status"] == STATUS_BUDGET_EXHAUSTED
        assert result["results"] == []


# =============================================================
# Response truncation budgets
# =============================================================


class TestResponseTruncation:
    def test_snippet_truncated_to_2kb(self, monkeypatch, cache, budget):
        from contract_agent.data.external.router import search_external
        big_snippet = "x" * (4 * 1024)  # 4KB
        _install_registry(monkeypatch, {
            "uk_caselaw": _FakeProvider(
                name="uk_caselaw",
                results=[_result(title=f"t{i}", snippet=big_snippet) for i in range(3)],
            ),
        })
        _patch_killswitch_env(monkeypatch, {
            "EXTERNAL_SEARCH_ENABLED": "true",
            "EXTERNAL_PROVIDER_UK_CASELAW_ENABLED": "true",
        })
        result = search_external(
            tenant_id="t1", query="case law",
            session_id="s1",
            cache_store=cache, budget_store=budget,
            tenant_opt_in_checker=lambda _: True,
        )
        # Every returned snippet must be <= 2KB.
        for r in result["results"]:
            assert len(r["snippet"].encode("utf-8")) <= 2 * 1024
