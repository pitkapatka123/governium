"""
International investment policy and arbitration provider
(UNCTAD Investment Policy Hub).

Queries the UNCTAD Investment Policy Hub for investor-state
arbitration awards, bilateral investment treaties, and investment
policy documents relevant to international engineering and
infrastructure disputes. This is the provider that covers
international arbitral tribunals (ICSID, UNCITRAL) that fall
outside the UK/EU courts.

Note: UNCTAD IPH does not publish a stable public JSON API at the
same ergonomic level as the UK providers. The implementation here
targets the search endpoint's JSON response. If the upstream feed
schema shifts, the provider returns [] and logs WARNING — the
router degrades to the other providers.
"""
from __future__ import annotations

import json
import logging
from urllib.parse import urlencode

from ..base import ExternalSearchProvider, AllowlistViolation
from ..types import ExternalResult

logger = logging.getLogger(__name__)

_BASE_URL = "https://investmentpolicy.unctad.org/api/search"


class UNCTADProvider(ExternalSearchProvider):
    """UNCTAD Investment Policy Hub provider (investor-state + BITs)."""

    _PROVIDER_NAME = "unctad"
    _ALLOWED_HOSTS = frozenset({"investmentpolicy.unctad.org"})

    def __init__(self, http=None):
        if http is None:
            import urllib3
            http = urllib3.PoolManager()
        self._http = http

    def search(
        self, query: str, top_k: int = 5
    ) -> list[ExternalResult]:
        if not query or not query.strip():
            return []

        params = {
            "q": query.strip(),
            "limit": str(min(max(top_k, 1), 20)),
            "format": "json",
        }
        url = f"{_BASE_URL}?{urlencode(params)}"

        try:
            self._validate_url(url)
        except AllowlistViolation as e:
            logger.warning("UNCTAD allowlist violation: %s", e)
            return []

        try:
            response = self._http.request(
                "GET",
                url,
                headers={
                    "Accept": "application/json",
                    "User-Agent": "Governium-ExternalSearch/1.0",
                },
                timeout=self._HTTP_TIMEOUT,
                redirect=False,
            )
        except Exception as e:
            logger.warning("UNCTAD request failed: %s", e)
            return []

        status = getattr(response, "status", None)
        if status is None or status >= 300:
            logger.warning("UNCTAD returned status=%s", status)
            return []

        try:
            raw = response.data
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            payload = json.loads(raw)
        except (json.JSONDecodeError, TypeError, UnicodeDecodeError) as e:
            logger.warning("UNCTAD JSON parse failed: %s", e)
            return []

        return self._parse(payload, top_k)

    def _parse(self, payload: dict, top_k: int) -> list[ExternalResult]:
        """
        Translate the UNCTAD IPH search payload into ExternalResult
        objects. Expected fields per item:
            - title (case name or treaty name)
            - citation (case number / BIT reference)
            - url / link
            - summary / description
            - date
            - tribunal (ICSID / UNCITRAL / PCA / ...)
        """
        results: list[ExternalResult] = []
        items = payload.get("results") or payload.get("data") or payload.get("items") or []
        if not isinstance(items, list):
            return []

        for item in items[:top_k]:
            if not isinstance(item, dict):
                continue
            title = item.get("title") or item.get("name") or ""
            citation = (
                item.get("citation")
                or item.get("case_number")
                or item.get("reference")
                or ""
            )
            url = item.get("url") or item.get("link") or ""
            snippet = (
                item.get("summary")
                or item.get("description")
                or item.get("abstract")
                or ""
            )
            date = str(item.get("date") or item.get("decision_date") or "")
            tribunal = item.get("tribunal") or item.get("forum") or "International"

            if not title and not citation:
                continue

            if url:
                try:
                    self._validate_url(url)
                except AllowlistViolation as e:
                    logger.warning(
                        "UNCTAD result URL rejected by allowlist: %s", e
                    )
                    url = ""

            results.append(ExternalResult(
                provider=self._PROVIDER_NAME,
                title=str(title),
                citation=str(citation),
                url=str(url),
                snippet=str(snippet),
                date=date,
                jurisdiction=str(tribunal),
            ))
        return results
