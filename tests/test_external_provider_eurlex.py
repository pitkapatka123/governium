"""
Tests for contract_agent/data/external/providers/eurlex.py.

Covers the CELLAR XML path, failure modes, allowlist enforcement,
DNS-based SSRF defense (P0-1), and response size cap (P1-3).
"""
from __future__ import annotations

import socket
from unittest.mock import MagicMock

import pytest

from contract_agent.data.external.base import AllowlistViolation
from contract_agent.data.external.providers.eurlex import EURLexProvider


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


_XML_PAYLOAD = b"""<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:dct="http://purl.org/dc/terms/">
  <entry>
    <title>Directive 2014/24/EU on public procurement</title>
    <summary>Rules for award of public contracts.</summary>
    <link href="https://publications.europa.eu/en/publication-detail/-/publication/abc"/>
    <dct:date>2014-02-26</dct:date>
    <dct:identifier>32014L0024</dct:identifier>
  </entry>
</feed>
"""


def _mock(status=200, data=_XML_PAYLOAD):
    r = MagicMock()
    r.status = status
    body_bytes = data if isinstance(data, bytes) else data.encode()
    r.data = body_bytes
    r.read = MagicMock(side_effect=lambda n=None: (
        body_bytes if n is None else body_bytes[:n]
    ))
    r.release_conn = MagicMock(return_value=None)
    return r


class TestEURLex:
    def test_happy_path_parses_xml(self):
        http = MagicMock()
        http.request.return_value = _mock()
        provider = EURLexProvider(http=http)
        results = provider.search("public procurement")
        assert len(results) == 1
        assert "Directive 2014/24/EU" in results[0].title
        assert results[0].citation == "32014L0024"
        assert results[0].provider == "eurlex"

    def test_calls_correct_host(self):
        http = MagicMock()
        http.request.return_value = _mock(200, b'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"></feed>')
        provider = EURLexProvider(http=http)
        provider.search("q")
        called_url = http.request.call_args[0][1]
        assert called_url.startswith("https://publications.europa.eu/")

    def test_4xx_returns_empty(self):
        http = MagicMock()
        http.request.return_value = _mock(404, b"not found")
        provider = EURLexProvider(http=http)
        assert provider.search("q") == []

    def test_malformed_xml_returns_empty(self):
        http = MagicMock()
        http.request.return_value = _mock(200, b"not xml")
        provider = EURLexProvider(http=http)
        assert provider.search("q") == []

    def test_timeout_returns_empty(self):
        http = MagicMock()
        http.request.side_effect = TimeoutError()
        provider = EURLexProvider(http=http)
        assert provider.search("q") == []

    def test_allowlist_rejects_other_host(self):
        with pytest.raises(AllowlistViolation):
            EURLexProvider._validate_url("https://evil.example/x")

    def test_response_size_cap_enforced(self, caplog):
        """P1-3: 3 MiB body must be rejected by the 2 MiB cap. EUR-Lex
        is particularly sensitive because stdlib xml.etree is not
        robust against maliciously-constructed XML; the size cap is
        the primary defense."""
        import logging
        oversize_body = b"<?xml?><feed>" + (b"x" * (3 * 1024 * 1024)) + b"</feed>"
        http = MagicMock()
        http.request.return_value = _mock(200, oversize_body)
        provider = EURLexProvider(http=http)
        with caplog.at_level(logging.WARNING):
            assert provider.search("q") == []
        assert any(
            "size cap" in rec.message.lower()
            for rec in caplog.records
        )
