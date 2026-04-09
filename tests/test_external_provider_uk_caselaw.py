"""
Tests for contract_agent/data/external/providers/uk_caselaw.py.

Covers happy path, 4xx/5xx, timeout, URL allowlist enforcement.
Uses MagicMock on the urllib3 PoolManager — no real HTTP.

Run from project root:
    python -m pytest tests/test_external_provider_uk_caselaw.py -v
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from contract_agent.data.external.providers.uk_caselaw import UKCaselawProvider
from contract_agent.data.external.base import AllowlistViolation


def _mock_response(status: int, body: bytes | str):
    r = MagicMock()
    r.status = status
    r.data = body if isinstance(body, (bytes, str)) else json.dumps(body).encode()
    return r


class TestUKCaselawHappyPath:
    def test_single_result(self):
        payload = {
            "results": [
                {
                    "name": "Obrascon Huarte Lain v AG for Gibraltar",
                    "neutral_citation": "[2014] EWHC 1028 (TCC)",
                    "uri": "https://caselaw.nationalarchives.gov.uk/ewhc/tcc/2014/1028",
                    "summary": "Time-bar under sub-clause 20.1.",
                    "date": "2014-04-16",
                    "court": "EWHC (TCC)",
                },
            ],
        }
        http = MagicMock()
        http.request.return_value = _mock_response(200, json.dumps(payload).encode())

        provider = UKCaselawProvider(http=http)
        results = provider.search("time bar sub-clause 20.1", top_k=5)

        assert len(results) == 1
        r = results[0]
        assert "Obrascon" in r.title
        assert r.citation == "[2014] EWHC 1028 (TCC)"
        assert r.provider == "uk_caselaw"
        assert "time-bar" in r.snippet.lower()

    def test_calls_correct_host(self):
        http = MagicMock()
        http.request.return_value = _mock_response(200, b'{"results": []}')
        provider = UKCaselawProvider(http=http)
        provider.search("query")

        called_url = http.request.call_args[0][1]
        assert called_url.startswith("https://caselaw.nationalarchives.gov.uk/")

    def test_passes_per_provider_timeout(self):
        http = MagicMock()
        http.request.return_value = _mock_response(200, b'{"results": []}')
        provider = UKCaselawProvider(http=http)
        provider.search("query")
        kwargs = http.request.call_args[1]
        assert kwargs["timeout"] == 8.0
        assert kwargs["redirect"] is False


class TestUKCaselawFailurePaths:
    def test_404_returns_empty(self):
        http = MagicMock()
        http.request.return_value = _mock_response(404, b"Not found")
        provider = UKCaselawProvider(http=http)
        assert provider.search("q") == []

    def test_500_returns_empty(self):
        http = MagicMock()
        http.request.return_value = _mock_response(500, b"Server error")
        provider = UKCaselawProvider(http=http)
        assert provider.search("q") == []

    def test_timeout_returns_empty(self):
        http = MagicMock()
        http.request.side_effect = TimeoutError("slow server")
        provider = UKCaselawProvider(http=http)
        assert provider.search("q") == []

    def test_malformed_json_returns_empty(self):
        http = MagicMock()
        http.request.return_value = _mock_response(200, b"not json")
        provider = UKCaselawProvider(http=http)
        assert provider.search("q") == []

    def test_empty_query_returns_empty(self):
        http = MagicMock()
        provider = UKCaselawProvider(http=http)
        assert provider.search("") == []
        assert http.request.call_count == 0


class TestUKCaselawAllowlist:
    def test_allowlist_rejects_result_url_outside_host(self):
        """If the upstream response carries a URL on a non-allowlisted
        host, the provider strips the URL but keeps the result."""
        payload = {
            "results": [
                {
                    "name": "Case X",
                    "neutral_citation": "[2020] EWHC 1",
                    "uri": "https://evil.example/steal",
                    "summary": "x",
                },
            ],
        }
        http = MagicMock()
        http.request.return_value = _mock_response(200, json.dumps(payload).encode())
        provider = UKCaselawProvider(http=http)
        results = provider.search("q")
        assert len(results) == 1
        assert results[0].url == ""  # stripped

    def test_allowlist_host_exactly(self):
        """Subdomain-expanded hosts are rejected even if the parent
        domain is allowlisted."""
        UKCaselawProvider._validate_url(
            "https://caselaw.nationalarchives.gov.uk/judgments/search?x=1"
        )
        with pytest.raises(AllowlistViolation):
            UKCaselawProvider._validate_url(
                "https://evil.caselaw.nationalarchives.gov.uk/steal"
            )

    def test_allowlist_rejects_http(self):
        with pytest.raises(AllowlistViolation):
            UKCaselawProvider._validate_url(
                "http://caselaw.nationalarchives.gov.uk/judgments"
            )

    def test_allowlist_rejects_userinfo(self):
        with pytest.raises(AllowlistViolation):
            UKCaselawProvider._validate_url(
                "https://user:pass@caselaw.nationalarchives.gov.uk/x"
            )

    def test_allowlist_rejects_fragment(self):
        with pytest.raises(AllowlistViolation):
            UKCaselawProvider._validate_url(
                "https://caselaw.nationalarchives.gov.uk/x#y"
            )
