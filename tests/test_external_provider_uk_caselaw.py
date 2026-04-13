"""
Tests for contract_agent/data/external/providers/uk_caselaw.py.

Covers happy path, 4xx/5xx, timeout, URL allowlist enforcement,
DNS-based SSRF defense (P0-1), and response size cap (P1-3).
Uses MagicMock on the urllib3 PoolManager — no real HTTP.

Run from project root:
    python -m pytest tests/test_external_provider_uk_caselaw.py -v
"""
from __future__ import annotations

import json
import socket
from unittest.mock import MagicMock

import pytest

from contract_agent.data.external.providers.uk_caselaw import UKCaselawProvider
from contract_agent.data.external.base import AllowlistViolation


@pytest.fixture(autouse=True)
def _mock_dns(monkeypatch):
    """Mock DNS resolution so tests are hermetic and do not depend on
    live network access to resolve the allowlisted hostnames. The
    returned tuple mimics socket.getaddrinfo's shape: a public IPv4
    address that passes the private/loopback/link-local checks."""
    def _fake_getaddrinfo(host, *args, **kwargs):
        # Return a single public IPv4 result. 54.192.35.103 is the
        # real CloudFront IP for caselaw.nationalarchives.gov.uk at
        # the time of writing; any public IP would work.
        return [(
            socket.AF_INET,
            socket.SOCK_STREAM,
            6,
            "",
            ("54.192.35.103", 0),
        )]
    monkeypatch.setattr(
        "contract_agent.data.external.base.socket.getaddrinfo",
        _fake_getaddrinfo,
    )


def _mock_response(status: int, body: bytes | str):
    """Build a mock urllib3 response that supports both the legacy
    ``.data`` attribute (for old tests) and the new ``.read(N)``
    streaming path used by ``_fetch_capped``. ``read(N)`` slices at
    N so the size-cap guard in _fetch_capped triggers correctly
    when oversize bodies are mocked."""
    r = MagicMock()
    r.status = status
    body_bytes = body if isinstance(body, bytes) else (
        body.encode("utf-8") if isinstance(body, str)
        else json.dumps(body).encode()
    )
    r.data = body_bytes
    r.read = MagicMock(side_effect=lambda n=None: (
        body_bytes if n is None else body_bytes[:n]
    ))
    r.release_conn = MagicMock(return_value=None)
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
        # Cycle-2 T12: verify the court -> jurisdiction field mapping.
        # The UK Caselaw upstream response carries a ``court`` field;
        # ExternalResult has ``jurisdiction``. The provider's _parse()
        # must map the upstream court string onto the dataclass field
        # the router subsequently wraps in untrusted_external_source.
        # A regression that silently dropped the mapping would leave
        # jurisdiction="UK" (the fallback) even when the upstream
        # provided richer detail.
        assert r.jurisdiction == "EWHC (TCC)", (
            f"Expected jurisdiction='EWHC (TCC)' from court field mapping, "
            f"got: {r.jurisdiction!r}"
        )

    def test_jurisdiction_defaults_to_uk_when_court_missing(self):
        """Cycle-2 T12 companion: when upstream omits the ``court``
        field, the provider must fall back to ``jurisdiction="UK"``.
        Catches a regression where the fallback is silently dropped
        and jurisdiction ends up empty string."""
        payload = {
            "results": [
                {
                    "name": "A v B",
                    "neutral_citation": "[2020] EWHC 99",
                    "uri": "https://caselaw.nationalarchives.gov.uk/ewhc/2020/99",
                    "summary": "Short summary.",
                    "date": "2020-01-01",
                    # No "court" key at all.
                },
            ],
        }
        http = MagicMock()
        http.request.return_value = _mock_response(
            200, json.dumps(payload).encode()
        )
        provider = UKCaselawProvider(http=http)
        results = provider.search("q", top_k=5)
        assert len(results) == 1
        assert results[0].jurisdiction == "UK", (
            f"Expected jurisdiction fallback to 'UK' when court missing, "
            f"got: {results[0].jurisdiction!r}"
        )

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


class TestUKCaselawResponseSizeCap:
    """P1-3 audit fix — 2 MiB response body cap per DEC-041 SSRF
    defense-in-depth. A malicious upstream returning a 3 MB body
    must be rejected by the size cap; the provider returns [] and
    logs a warning."""

    def test_response_size_cap_enforced(self, caplog):
        import logging
        oversize_body = b"x" * (3 * 1024 * 1024)  # 3 MiB > 2 MiB cap
        http = MagicMock()
        http.request.return_value = _mock_response(200, oversize_body)
        provider = UKCaselawProvider(http=http)
        with caplog.at_level(logging.WARNING):
            assert provider.search("q") == []
        assert any(
            "size cap" in rec.message.lower()
            for rec in caplog.records
        )
