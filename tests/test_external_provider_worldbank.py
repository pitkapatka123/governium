"""
Tests for contract_agent/data/external/providers/worldbank.py —
the DORMANT skeleton provider (D-C2).

The provider's own search() runs unconditionally; the killswitch
lives on the router's side. These tests confirm the provider is
importable, parses its documented payload shape, respects the
allowlist, AND that the router SKIPS it by default per the
EXTERNAL_PROVIDER_WORLDBANK_ENABLED="false" default.

Run from project root:
    python -m pytest tests/test_external_provider_worldbank.py -v
"""
from __future__ import annotations

import json
import os
import socket
from unittest.mock import MagicMock

import pytest

from contract_agent.data.external.base import AllowlistViolation
from contract_agent.data.external.providers.worldbank import WorldBankProvider


@pytest.fixture(autouse=True)
def _mock_dns(monkeypatch):
    """Hermetic DNS: resolve every allowlisted host to a public IP."""
    def _fake_getaddrinfo(host, *args, **kwargs):
        return [(
            socket.AF_INET, socket.SOCK_STREAM, 6, "",
            ("93.184.216.34", 0),
        )]
    monkeypatch.setattr(
        "contract_agent.data.external.base.socket.getaddrinfo",
        _fake_getaddrinfo,
    )


def _mock(status=200, data=None):
    if data is None:
        data = json.dumps({
            "documents": {
                "W1": {
                    "display_title": "World Bank Procurement Framework",
                    "id": "WB-2016-001",
                    "url": "https://search.worldbank.org/documents/detail/W1",
                    "abstracts": "Procurement rules for bank-financed projects.",
                    "docdt": "2016-07-01",
                },
            },
        }).encode()
    r = MagicMock()
    r.status = status
    body_bytes = data if isinstance(data, bytes) else data.encode()
    r.data = body_bytes
    r.read = MagicMock(side_effect=lambda n=None: (
        body_bytes if n is None else body_bytes[:n]
    ))
    r.release_conn = MagicMock(return_value=None)
    return r


class TestWorldBankSkeleton:
    def test_provider_is_importable(self):
        """The skeleton must be present and importable — D-C2 contract.
        Flipping the killswitch should be a one-env-var change."""
        assert WorldBankProvider._PROVIDER_NAME == "worldbank"
        assert "search.worldbank.org" in WorldBankProvider._ALLOWED_HOSTS

    def test_default_killswitch_is_false(self):
        """EXTERNAL_PROVIDER_WORLDBANK_ENABLED must default to "false"
        per D-C2. Not "False" (capitalised) — the env-var convention
        is lowercase truthy strings."""
        from contract_agent import config as cfg
        # Either the module-level constant (if the env var is unset) or
        # a test-time override MUST default to "false".
        default_from_config = cfg.EXTERNAL_PROVIDER_WORLDBANK_ENABLED
        env_override = os.environ.get("EXTERNAL_PROVIDER_WORLDBANK_ENABLED")
        if env_override is not None:
            # Test running with explicit override — skip the default check.
            pytest.skip("env var override active")
        assert str(default_from_config).lower() == "false"

    def test_happy_path_parses_wds_shape(self):
        http = MagicMock()
        http.request.return_value = _mock()
        provider = WorldBankProvider(http=http)
        results = provider.search("procurement")
        assert len(results) == 1
        assert "Procurement Framework" in results[0].title
        assert results[0].provider == "worldbank"

    def test_calls_correct_host(self):
        http = MagicMock()
        http.request.return_value = _mock()
        provider = WorldBankProvider(http=http)
        provider.search("q")
        called_url = http.request.call_args[0][1]
        assert called_url.startswith("https://search.worldbank.org/")

    def test_timeout_returns_empty(self):
        http = MagicMock()
        http.request.side_effect = TimeoutError()
        provider = WorldBankProvider(http=http)
        assert provider.search("q") == []

    def test_allowlist_rejects_other_host(self):
        with pytest.raises(AllowlistViolation):
            WorldBankProvider._validate_url("https://other.example/x")

    def test_response_size_cap_enforced(self, caplog):
        """P1-3: 3 MiB body rejected by 2 MiB cap. World Bank is
        dormant in production but the defense still applies so the
        killswitch flip is a true zero-code change."""
        import logging
        oversize_body = b"x" * (3 * 1024 * 1024)
        http = MagicMock()
        http.request.return_value = _mock(200, oversize_body)
        provider = WorldBankProvider(http=http)
        with caplog.at_level(logging.WARNING):
            assert provider.search("q") == []
        assert any(
            "size cap" in rec.message.lower()
            for rec in caplog.records
        )


class TestRouterSkipsWorldBankByDefault:
    def test_router_skips_worldbank_with_default_killswitch(self, monkeypatch):
        """Router-level dead-code test to keep the skeleton from bit-rotting.
        With the default EXTERNAL_PROVIDER_WORLDBANK_ENABLED="false",
        the router must place "worldbank" in providers_skipped (NOT
        providers_failed — the distinction is load-bearing for the
        audit trail)."""
        import secrets
        import boto3
        from moto import mock_aws
        from contract_agent.data.external.cache import ExternalCacheStore
        from contract_agent.data.external.budget import ExternalBudgetStore

        TABLE_NAME = "governium-test-tenant-data"
        _TEST_HMAC_KEY = secrets.token_bytes(32)

        with mock_aws():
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
            resource.Table(TABLE_NAME).put_item(Item={
                "PK": "TENANT#t1",
                "SK": "SESSION#s1",
                "messages": "[]",
            })

            import contract_agent.config as cfg
            monkeypatch.setattr(cfg, "get_external_cache_hmac_key", lambda: _TEST_HMAC_KEY)
            monkeypatch.setattr(cfg, "DYNAMODB_TABLE", TABLE_NAME)
            monkeypatch.setattr(cfg, "EXTERNAL_SEARCH_ENABLED", "true")
            monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_UK_CASELAW_ENABLED", "true")
            monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_WORLDBANK_ENABLED", "false")
            monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_EURLEX_ENABLED", "false")
            monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_UK_LEGISLATION_ENABLED", "false")
            monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_UNCTAD_ENABLED", "false")

            cache = ExternalCacheStore(TABLE_NAME, dynamodb_resource=resource)
            budget = ExternalBudgetStore(TABLE_NAME, dynamodb_resource=resource)

            # Install a registry where worldbank is listed but disabled.
            from contract_agent.data.external import router as router_mod

            class _FakeProvider:
                def search(self, q, top_k=5):
                    return []

            registry = [
                ("uk_caselaw", "EXTERNAL_PROVIDER_UK_CASELAW_ENABLED",
                 lambda: _FakeProvider()),
                ("worldbank", "EXTERNAL_PROVIDER_WORLDBANK_ENABLED",
                 lambda: _FakeProvider()),
            ]
            monkeypatch.setattr(router_mod, "_PROVIDER_REGISTRY", registry)

            from contract_agent.data.external.router import search_external
            result = search_external(
                tenant_id="t1", query="q", session_id="s1",
                cache_store=cache, budget_store=budget,
                tenant_opt_in_checker=lambda _: True,
            )
            assert "worldbank" in result["providers_skipped"]
            assert "worldbank" not in result["providers_failed"]
            assert "worldbank" not in result["providers_queried"]
