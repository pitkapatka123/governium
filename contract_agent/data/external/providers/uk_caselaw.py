"""
UK public case-law provider.

Queries the UK National Archives Find Caselaw search API
(https://caselaw.nationalarchives.gov.uk) for judgments matching
the user's query. This is the backbone of the external search
layer for construction-contract precedent because the UK courts
(EWHC, EWCA, UKSC) produce the bulk of the English-language
construction case law the product serves.

Nominative fair use of case captions is lawful — the provider
returns documents identified by their public citations ("[2014]
EWHC 1028 (TCC)") and the agent passes the citation through
verbatim. No brand or rights-holder mark is reproduced in the
product's own source. See DEC-031 for the brand-safety discipline.

The provider is a thin HTTPS client. It does NOT own translation,
caching, ranking, or budget — those are the router's responsibilities.
It ONLY transforms (query -> HTTP request -> JSON parse -> list of
ExternalResult).
"""
from __future__ import annotations

import json
import logging
from urllib.parse import urlencode

from ..base import (
    AllowlistViolation,
    ExternalSearchProvider,
    ProviderHttpError,
    ProviderSizeExceeded,
)
from ..types import ExternalResult

logger = logging.getLogger(__name__)

_BASE_URL = "https://caselaw.nationalarchives.gov.uk/judgments/search"


class UKCaselawProvider(ExternalSearchProvider):
    """UK public case-law provider (UK National Archives Find Caselaw)."""

    _PROVIDER_NAME = "uk_caselaw"
    _ALLOWED_HOSTS = frozenset({"caselaw.nationalarchives.gov.uk"})

    def __init__(self, http=None):
        """
        Accept an optional urllib3 PoolManager for test injection. In
        production the router passes its own pool so all providers
        share one connection pool.
        """
        if http is None:
            import urllib3
            http = urllib3.PoolManager()
        self._http = http

    def search(
        self, query: str, top_k: int = 5
    ) -> list[ExternalResult]:
        """
        Execute a search against Find Caselaw and return up to
        ``top_k`` normalized results. Never raises on provider-side
        failures — returns [] and logs at WARNING.
        """
        if not query or not query.strip():
            return []

        params = {
            "query": query.strip(),
            "per_page": str(min(max(top_k, 1), 20)),
            "order": "relevance",
            "format": "json",
        }
        url = f"{_BASE_URL}?{urlencode(params)}"

        # _fetch_capped runs _validate_url (including DNS resolution
        # + private-IP rejection per P0-1), enforces the 2 MiB
        # response cap, and rejects HTTP >= 400. All failures collapse
        # into a WARNING log and an empty result list — same fail-
        # open-to-next-provider discipline as before.
        try:
            raw_bytes = self._fetch_capped(
                url,
                headers={
                    "Accept": "application/json",
                    "User-Agent": "Governium-ExternalSearch/1.0",
                },
            )
        except AllowlistViolation as e:
            logger.warning("UK Caselaw allowlist violation: %s", e)
            return []
        except ProviderSizeExceeded as e:
            logger.warning("UK Caselaw response size cap exceeded: %s", e)
            return []
        except ProviderHttpError as e:
            logger.warning("UK Caselaw HTTP error: %s", e)
            return []
        except Exception as e:
            logger.warning("UK Caselaw request failed: %s", e)
            return []

        try:
            raw = raw_bytes.decode("utf-8", errors="replace")
            payload = json.loads(raw)
        except (json.JSONDecodeError, TypeError, UnicodeDecodeError) as e:
            logger.warning("UK Caselaw JSON parse failed: %s", e)
            return []

        return self._parse(payload, top_k)

    def _parse(self, payload: dict, top_k: int) -> list[ExternalResult]:
        """
        Translate the Find Caselaw JSON payload into ExternalResult
        objects. The upstream schema uses a ``results`` list of
        judgment summaries with fields:
            - name / case_name
            - neutral_citation
            - uri / url
            - summary / content_summary
            - date / judgment_date
            - court
        """
        results: list[ExternalResult] = []
        items = payload.get("results") or payload.get("items") or []
        if not isinstance(items, list):
            return []

        for item in items[:top_k]:
            if not isinstance(item, dict):
                continue
            title = (
                item.get("name")
                or item.get("case_name")
                or item.get("title")
                or ""
            )
            citation = (
                item.get("neutral_citation")
                or item.get("citation")
                or ""
            )
            url = item.get("uri") or item.get("url") or ""
            snippet = (
                item.get("summary")
                or item.get("content_summary")
                or item.get("snippet")
                or ""
            )
            date = item.get("date") or item.get("judgment_date") or ""
            court = item.get("court") or ""

            if not title and not citation:
                continue

            # Validate each URL before storing it — a malicious or buggy
            # upstream payload cannot smuggle a non-allowlisted URL into
            # the cache or the tool response.
            if url:
                try:
                    self._validate_url(url)
                except AllowlistViolation as e:
                    logger.warning(
                        "UK Caselaw result URL rejected by allowlist: %s", e
                    )
                    url = ""

            results.append(ExternalResult(
                provider=self._PROVIDER_NAME,
                title=str(title),
                citation=str(citation),
                url=str(url),
                snippet=str(snippet),
                date=str(date),
                jurisdiction=str(court) or "UK",
            ))
        return results
