"""
Tests for contract_agent/data/external/providers/uk_legislation.py.
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from contract_agent.data.external.base import AllowlistViolation
from contract_agent.data.external.providers.uk_legislation import (
    UKLegislationProvider,
)


def _mock(status=200, data=None):
    if data is None:
        data = json.dumps({
            "results": [
                {
                    "title": "Construction Act 1996",
                    "id": "ukpga/1996/53",
                    "url": "https://www.legislation.gov.uk/ukpga/1996/53",
                    "summary": "Housing Grants, Construction and Regeneration Act 1996.",
                    "year": 1996,
                },
            ],
        }).encode()
    r = MagicMock()
    r.status = status
    r.data = data
    return r


class TestUKLegislation:
    def test_happy_path(self):
        http = MagicMock()
        http.request.return_value = _mock()
        provider = UKLegislationProvider(http=http)
        results = provider.search("housing grants")
        assert len(results) == 1
        assert "Construction Act" in results[0].title
        assert results[0].provider == "uk_legislation"

    def test_calls_correct_host(self):
        http = MagicMock()
        http.request.return_value = _mock()
        provider = UKLegislationProvider(http=http)
        provider.search("q")
        called_url = http.request.call_args[0][1]
        assert called_url.startswith("https://www.legislation.gov.uk/")

    def test_4xx_returns_empty(self):
        http = MagicMock()
        http.request.return_value = _mock(status=404, data=b"nope")
        provider = UKLegislationProvider(http=http)
        assert provider.search("q") == []

    def test_timeout_returns_empty(self):
        http = MagicMock()
        http.request.side_effect = TimeoutError()
        provider = UKLegislationProvider(http=http)
        assert provider.search("q") == []

    def test_allowlist_rejects_other_host(self):
        with pytest.raises(AllowlistViolation):
            UKLegislationProvider._validate_url("https://other.example/x")
