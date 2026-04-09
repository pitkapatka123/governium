"""
EU legislation and case-law provider (EUR-Lex CELLAR).

Queries the CELLAR REST search endpoint
(https://publications.europa.eu) for EU legislation, directives,
regulations, and CJEU case law. CELLAR's native serialisation is
XML with several SKOS / DCTerms namespaces; we use stdlib
``xml.etree.ElementTree`` to parse — no ``lxml`` dependency per
the perf-lens budget.

XML parser hardening (P1-3):
    We use stdlib ``xml.etree.ElementTree``. Python 3.7.1+ ships
    with external entity expansion disabled by default in stdlib
    ElementTree (see CPython issue #17239), which mitigates the
    "billion laughs" and XXE classes of XML bomb attacks at the
    parser level. We do NOT add a ``defusedxml`` dependency — per
    the perf-lens budget no new deps are allowed in the audit-fix
    commit. The primary defense against a malicious upstream
    returning a multi-GB XML blob is the ``_fetch_capped`` size cap
    enforced by the base class (2 MiB hard limit), combined with
    the 8-second per-provider HTTP timeout.

The provider handles the happy path and the common failure
modes (non-200, malformed XML, missing fields). All failures are
logged at WARNING and return [] — never raise.
"""
from __future__ import annotations

import logging
from urllib.parse import urlencode
from xml.etree import ElementTree as ET

from ..base import (
    AllowlistViolation,
    ExternalSearchProvider,
    ProviderHttpError,
    ProviderSizeExceeded,
)
from ..types import ExternalResult

logger = logging.getLogger(__name__)

_BASE_URL = "https://publications.europa.eu/webapi/rdf/sparql"

# Namespaces used by the CELLAR XML responses. If CELLAR changes
# these the provider returns [] rather than raising — a schema drift
# is a provider-side incident, not a Governium incident.
_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "cdm": "http://publications.europa.eu/ontology/cdm#",
    "dc": "http://purl.org/dc/elements/1.1/",
    "dct": "http://purl.org/dc/terms/",
}


class EURLexProvider(ExternalSearchProvider):
    """EU legislation + case-law provider (EUR-Lex CELLAR)."""

    _PROVIDER_NAME = "eurlex"
    _ALLOWED_HOSTS = frozenset({"publications.europa.eu"})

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

        # CELLAR accepts a SPARQL query via POST or a simple text
        # search via GET on the SPARQL endpoint. We use the text
        # search form for simplicity; the upstream endpoint treats
        # the ``query`` param as a full-text predicate and returns
        # a results feed.
        params = {
            "query": query.strip(),
            "format": "application/xml",
            "limit": str(min(max(top_k, 1), 20)),
        }
        url = f"{_BASE_URL}?{urlencode(params)}"

        try:
            raw_bytes = self._fetch_capped(
                url,
                headers={
                    "Accept": "application/xml",
                    "User-Agent": "Governium-ExternalSearch/1.0",
                },
            )
        except AllowlistViolation as e:
            logger.warning("EUR-Lex allowlist violation: %s", e)
            return []
        except ProviderSizeExceeded as e:
            logger.warning("EUR-Lex response size cap exceeded: %s", e)
            return []
        except ProviderHttpError as e:
            logger.warning("EUR-Lex HTTP error: %s", e)
            return []
        except Exception as e:
            logger.warning("EUR-Lex request failed: %s", e)
            return []

        try:
            raw = raw_bytes.decode("utf-8", errors="replace")
            root = ET.fromstring(raw)
        except (ET.ParseError, TypeError, UnicodeDecodeError) as e:
            logger.warning("EUR-Lex XML parse failed: %s", e)
            return []

        return self._parse(root, top_k)

    def _parse(self, root, top_k: int) -> list[ExternalResult]:
        """
        Extract ExternalResult objects from the CELLAR Atom/XML feed.

        The feed is an <atom:feed> with <atom:entry> children. Each
        entry carries <atom:title>, <atom:summary>, <atom:link>, and
        Dublin Core date fields. We also accept a flat <result> or
        <entry> shape as a fallback — CELLAR has delivered both over
        time depending on the request path.
        """
        results: list[ExternalResult] = []

        entries = root.findall("atom:entry", _NS)
        if not entries:
            entries = root.findall(".//entry")
        if not entries:
            entries = root.findall(".//result")

        for entry in entries[:top_k]:
            title = self._text(entry, ["atom:title", "title"])
            snippet = self._text(entry, ["atom:summary", "summary", "abstract"])
            date = self._text(entry, ["dct:date", "dc:date", "date"])
            citation = self._text(
                entry, ["dct:identifier", "dc:identifier", "identifier"]
            )

            # Link can appear as an <atom:link href="..."/> attribute
            # or as a nested <url> element.
            url = ""
            link_el = entry.find("atom:link", _NS)
            if link_el is not None:
                url = link_el.get("href", "") or ""
            if not url:
                url = self._text(entry, ["url", "link"])

            if url:
                try:
                    self._validate_url(url)
                except AllowlistViolation as e:
                    logger.warning(
                        "EUR-Lex result URL rejected by allowlist: %s", e
                    )
                    url = ""

            if not title and not citation:
                continue

            results.append(ExternalResult(
                provider=self._PROVIDER_NAME,
                title=title,
                citation=citation,
                url=url,
                snippet=snippet,
                date=date,
                jurisdiction="EU",
            ))

        return results

    @staticmethod
    def _text(entry, paths: list[str]) -> str:
        """Try a list of XPath-style child tags and return the first
        non-empty text. Kept static to keep parsing stateless."""
        for p in paths:
            if ":" in p:
                el = entry.find(p, _NS)
            else:
                el = entry.find(p)
            if el is not None and el.text:
                return el.text.strip()
        return ""
