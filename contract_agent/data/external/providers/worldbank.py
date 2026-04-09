"""
World Bank Open Documents provider — DORMANT SKELETON.

D-C2: deferred by the user until Legal signs off on the Schrems II
cross-border transfer analysis. The module is present and testable
so that flipping the EXTERNAL_PROVIDER_WORLDBANK_ENABLED env var
from "false" (the default) to "true" turns the provider on without
any code change.

The router consults config.EXTERNAL_PROVIDER_WORLDBANK_ENABLED
BEFORE instantiating this class and skips it when the flag is
false. If the flag is true, the router calls search() and behaves
exactly as it does for the other 4 providers.

DO NOT delete this file. DO NOT inline the placeholder with a
raise or a pass. The shape of this module is the acceptance
criterion for D-C2 — a zero-code enable path.
"""
from __future__ import annotations

import json
import logging
from urllib.parse import urlencode

from ..base import ExternalSearchProvider, AllowlistViolation
from ..types import ExternalResult

logger = logging.getLogger(__name__)

_BASE_URL = "https://search.worldbank.org/api/v2/wds"


class WorldBankProvider(ExternalSearchProvider):
    """World Bank Open Documents provider (DORMANT until Legal sign-off)."""

    _PROVIDER_NAME = "worldbank"
    _ALLOWED_HOSTS = frozenset({"search.worldbank.org"})

    def __init__(self, http=None):
        if http is None:
            import urllib3
            http = urllib3.PoolManager()
        self._http = http

    def search(
        self, query: str, top_k: int = 5
    ) -> list[ExternalResult]:
        """
        Real implementation — ready to light up when the killswitch
        flips. The router is what actually gates the activation; this
        module does not check its own killswitch because a provider
        that checks a global kill feels subtly wrong (the router's
        responsibility is fan-out policy, the provider's is transport
        and parsing).
        """
        if not query or not query.strip():
            return []

        params = {
            "qterm": query.strip(),
            "format": "json",
            "rows": str(min(max(top_k, 1), 20)),
        }
        url = f"{_BASE_URL}?{urlencode(params)}"

        try:
            self._validate_url(url)
        except AllowlistViolation as e:
            logger.warning("World Bank allowlist violation: %s", e)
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
            logger.warning("World Bank request failed: %s", e)
            return []

        status = getattr(response, "status", None)
        if status is None or status >= 300:
            logger.warning("World Bank returned status=%s", status)
            return []

        try:
            raw = response.data
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            payload = json.loads(raw)
        except (json.JSONDecodeError, TypeError, UnicodeDecodeError) as e:
            logger.warning("World Bank JSON parse failed: %s", e)
            return []

        return self._parse(payload, top_k)

    def _parse(self, payload: dict, top_k: int) -> list[ExternalResult]:
        results: list[ExternalResult] = []
        # The WDS API wraps documents inside a "documents" dict keyed
        # by document id. We flatten it to a list before iterating.
        raw_docs = payload.get("documents") or {}
        if isinstance(raw_docs, dict):
            items = list(raw_docs.values())
        elif isinstance(raw_docs, list):
            items = raw_docs
        else:
            items = []

        for item in items[:top_k]:
            if not isinstance(item, dict):
                continue
            title = item.get("display_title") or item.get("title") or ""
            citation = item.get("id") or item.get("docna") or ""
            url = item.get("url_friendly_title") or item.get("url") or ""
            snippet = item.get("abstracts") or item.get("summary") or ""
            if isinstance(snippet, dict):
                snippet = snippet.get("cdata!", "") or ""
            date = str(item.get("docdt") or item.get("date") or "")

            if not title and not citation:
                continue

            if url:
                try:
                    self._validate_url(url)
                except AllowlistViolation as e:
                    logger.warning(
                        "World Bank result URL rejected by allowlist: %s", e
                    )
                    url = ""

            results.append(ExternalResult(
                provider=self._PROVIDER_NAME,
                title=str(title),
                citation=str(citation),
                url=str(url),
                snippet=str(snippet),
                date=date,
                jurisdiction="International",
            ))
        return results
