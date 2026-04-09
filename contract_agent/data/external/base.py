"""
ExternalSearchProvider ABC — the single contract all concrete
providers inherit from.

Responsibilities (DEC-041, DEC-052, DEC-053):
    - Enforce the per-provider HTTPS allowlist at CALL time, not init
      time. Every invocation of the HTTP layer must pass through
      _validate_url() first. A compromised provider module cannot be
      coerced into calling the AWS metadata service or any other
      unauthorised host (SSRF defense).
    - Enforce the 8-second per-provider HTTP timeout via the
      _HTTP_TIMEOUT class attribute. Concrete providers MUST pass
      timeout=self._HTTP_TIMEOUT to every urllib3 request.
    - Keep the method signature synchronous: search(query, top_k). The
      router runs concrete providers in a ThreadPoolExecutor so any
      asyncio would fork the codebase's mental model.

Cross-workstream note for the infra-engineer (DEC-044):
    The following hostnames MUST be allowlisted on the Lambda's egress
    path (NAT Gateway route + Security Group egress + optional
    Network Firewall allowlist) before external search can work at
    runtime:

      - caselaw.nationalarchives.gov.uk  (UK National Archives Find Caselaw)
      - publications.europa.eu           (EUR-Lex CELLAR)
      - www.legislation.gov.uk           (UK Legislation REST)
      - investmentpolicy.unctad.org      (UNCTAD Investment Policy Hub)
      - search.worldbank.org             (World Bank Open Documents — dormant, DEC-043)

    Model this on the existing IAM note block in config.py. See
    DEC-044 for the rationale: the allowlist at the network layer is
    defense-in-depth on top of the per-provider _ALLOWED_HOSTS class
    attribute enforced here in Python. If either layer breaks the
    other still stops a compromised provider from reaching the
    metadata service.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from urllib.parse import urlsplit

from .types import ExternalResult


class AllowlistViolation(ValueError):
    """
    Raised when a provider tries to make an HTTP call to a URL that
    is not in its _ALLOWED_HOSTS allowlist, or when the URL fails any
    of the other hard checks (non-HTTPS, userinfo present, fragment
    present, malformed). The router catches this and logs it as a
    provider failure — the search as a whole continues with whatever
    other providers are still alive.
    """


class ExternalSearchProvider(ABC):
    """
    Abstract base class for all external case-law / legislation /
    investment-policy search providers.

    Concrete subclasses set _ALLOWED_HOSTS and _PROVIDER_NAME class
    attributes and implement search(). Everything else — allowlist
    enforcement, HTTPS check, redirect discipline, timeout — lives
    here so the rules cannot drift between providers.
    """

    # Per-provider HTTPS host allowlist. Concrete subclasses OVERRIDE
    # this with a frozenset of exact hostnames they are allowed to
    # contact. No wildcards, no subdomain expansion, no http. The
    # router's URL validator rejects anything not in this set.
    _ALLOWED_HOSTS: frozenset[str] = frozenset()

    # Canonical provider name. Used for structured tool responses,
    # cache keys (DEC-045), audit records, killswitch env var
    # resolution, and the "providers_skipped" / "providers_failed"
    # arrays. Must match the module filename without .py.
    _PROVIDER_NAME: str = "undefined"

    # Hard per-provider HTTP timeout (DEC-052 / perf budget rules).
    # Concrete subclasses MUST pass timeout=self._HTTP_TIMEOUT to every
    # urllib3 request they make. The router also wraps each provider
    # future in an 8-second as_completed() slot for defense-in-depth.
    _HTTP_TIMEOUT: float = 8.0

    @abstractmethod
    def search(
        self, query: str, top_k: int = 5
    ) -> list[ExternalResult]:
        """
        Search the provider for ``query`` and return up to ``top_k``
        normalized results.

        MUST be synchronous. MUST NOT raise on network / parse / rate-
        limit errors — return an empty list instead and log at WARNING.
        The only exception types that propagate out of a provider are
        AllowlistViolation (raised by _validate_url) and any bug-class
        error that slipped past the provider's own try/except — the
        router wraps the entire search() call in a try/except and
        treats both as a provider failure.
        """

    @classmethod
    def _validate_url(cls, url: str) -> None:
        """
        Enforce DEC-041 on every outbound URL BEFORE the HTTP request
        fires. Raises AllowlistViolation with a descriptive message
        on any failure.

        Rules:
            1. Scheme MUST be ``https``. No http, no file, no gopher.
            2. Host MUST be an exact member of cls._ALLOWED_HOSTS.
               No wildcards, no subdomain expansion (a provider with
               ``example.com`` in its allowlist cannot reach
               ``evil.example.com``).
            3. No userinfo (user:password@host). These are a classic
               SSRF vector for bypassing host-based filters.
            4. No URL fragment (#...). Fragments are client-side only
               and a provider that constructs one has a bug; better
               to fail loudly than silently send a request with a
               fragment the server ignores.
            5. Host cannot be empty.

        Why class-level and not instance-level: the allowlist is a
        STATIC property of the provider. Storing it on an instance
        would let callers pass in their own allowlist via constructor
        arguments, which defeats the defense. Class-level means only
        a code change (and a PR review) can widen the allowlist.
        """
        if not url:
            raise AllowlistViolation("Empty URL")

        try:
            parts = urlsplit(url)
        except ValueError as e:
            raise AllowlistViolation(f"Malformed URL: {url!r} ({e})") from e

        if parts.scheme != "https":
            raise AllowlistViolation(
                f"URL scheme must be https, got {parts.scheme!r} in {url!r}"
            )

        # userinfo appears in parts.username / parts.password; we reject
        # any non-None value.
        if parts.username or parts.password:
            raise AllowlistViolation(
                f"URL must not contain userinfo: {url!r}"
            )

        if parts.fragment:
            raise AllowlistViolation(
                f"URL must not contain a fragment: {url!r}"
            )

        host = parts.hostname or ""
        if not host:
            raise AllowlistViolation(f"URL has no host: {url!r}")

        # Exact-match against the class allowlist. We normalise to
        # lowercase here because the ALLOWED_HOSTS frozensets are
        # always lowercase (hostnames are case-insensitive).
        if host.lower() not in cls._ALLOWED_HOSTS:
            raise AllowlistViolation(
                f"Host {host!r} not in allowlist for provider "
                f"{cls._PROVIDER_NAME!r}: {url!r}"
            )
