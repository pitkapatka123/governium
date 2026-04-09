"""
Tests for contract_agent/data/external/providers/unctad.py.
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from contract_agent.data.external.base import AllowlistViolation
from contract_agent.data.external.providers.unctad import UNCTADProvider


def _mock(status=200, data=None):
    if data is None:
        data = json.dumps({
            "results": [
                {
                    "title": "Investor v State",
                    "case_number": "ICSID Case No. ARB/12/34",
                    "url": "https://investmentpolicy.unctad.org/investment-dispute-settlement/cases/1",
                    "summary": "International investment tribunal decision.",
                    "date": "2019-06-01",
                    "tribunal": "ICSID",
                },
            ],
        }).encode()
    r = MagicMock()
    r.status = status
    r.data = data
    return r


class TestUNCTAD:
    def test_happy_path(self):
        http = MagicMock()
        http.request.return_value = _mock()
        provider = UNCTADProvider(http=http)
        results = provider.search("investor state")
        assert len(results) == 1
        assert "Investor v State" in results[0].title
        assert results[0].provider == "unctad"
        assert "ICSID" in results[0].jurisdiction

    def test_calls_correct_host(self):
        http = MagicMock()
        http.request.return_value = _mock()
        provider = UNCTADProvider(http=http)
        provider.search("q")
        called_url = http.request.call_args[0][1]
        assert called_url.startswith("https://investmentpolicy.unctad.org/")

    def test_4xx_returns_empty(self):
        http = MagicMock()
        http.request.return_value = _mock(status=404, data=b"nope")
        provider = UNCTADProvider(http=http)
        assert provider.search("q") == []

    def test_timeout_returns_empty(self):
        http = MagicMock()
        http.request.side_effect = TimeoutError()
        provider = UNCTADProvider(http=http)
        assert provider.search("q") == []

    def test_allowlist_rejects_other_host(self):
        with pytest.raises(AllowlistViolation):
            UNCTADProvider._validate_url("https://other.example/x")
