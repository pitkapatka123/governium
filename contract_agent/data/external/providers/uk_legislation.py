"""
UK public legislation provider (legislation.gov.uk REST API).

Queries the UK government's legislation database for statutes,
statutory instruments, and regulations that are relevant to the
user's query. This is the statute-side complement to the UK
Caselaw provider (judgments).

The API returns Atom XML by default; we request JSON via the
``application/json`` Accept header.
"""
from __future__ import annotations

import json
import logging
from urllib.parse import urlencode

from ..base import ExternalSearchProvider, AllowlistViolation
from ..types import ExternalResult

logger = logging.getLogger(__name__)

_BASE_URL = "https://www.legislation.gov.uk/search"


class UKLegislationProvider(ExternalSearchProvider):
    """UK public legislation provider (legislation.gov.uk)."""

    _PROVIDER_NAME = "uk_legislation"
    _ALLOWED_HOSTS = frozenset({"www.legislation.gov.uk"})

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
            "text": query.strip(),
            "results-count": str(min(max(top_k, 1), 20)),
        }
        url = f"{_BASE_URL}?{urlencode(params)}"

        try:
            self._validate_url(url)
        except AllowlistViolation as e:
            logger.warning("UK Legislation allowlist violation: %s", e)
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
            logger.warning("UK Legislation request failed: %s", e)
            return []

        status = getattr(response, "status", None)
        if status is None or status >= 300:
            logger.warning("UK Legislation returned status=%s", status)
            return []

        try:
            raw = response.data
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            payload = json.loads(raw)
        except (json.JSONDecodeError, TypeError, UnicodeDecodeError) as e:
            logger.warning("UK Legislation JSON parse failed: %s", e)
            return []

        return self._parse(payload, top_k)

    def _parse(self, payload: dict, top_k: int) -> list[ExternalResult]:
        """
        Translate the legislation.gov.uk search payload into
        ExternalResult objects. The upstream response carries a
        ``results`` list of statute summaries with fields:
            - title
            - id / legislation_id
            - url / self_link
            - summary / description
            - year
            - type (ukpga, uksi, ...)
        """
        results: list[ExternalResult] = []
        items = payload.get("results") or payload.get("items") or []
        if not isinstance(items, list):
            return []

        for item in items[:top_k]:
            if not isinstance(item, dict):
                continue
            title = item.get("title") or ""
            citation = (
                item.get("id")
                or item.get("legislation_id")
                or item.get("reference")
                or ""
            )
            url = item.get("url") or item.get("self_link") or ""
            snippet = (
                item.get("summary")
                or item.get("description")
                or ""
            )
            date = str(item.get("year") or item.get("date") or "")

            if not title and not citation:
                continue

            if url:
                try:
                    self._validate_url(url)
                except AllowlistViolation as e:
                    logger.warning(
                        "UK Legislation result URL rejected by allowlist: %s", e
                    )
                    url = ""

            results.append(ExternalResult(
                provider=self._PROVIDER_NAME,
                title=str(title),
                citation=str(citation),
                url=str(url),
                snippet=str(snippet),
                date=date,
                jurisdiction="UK",
            ))
        return results
