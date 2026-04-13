"""
ExternalSearchProvider ABC — the single contract all concrete
providers inherit from.

Responsibilities (DEC-041, DEC-052, DEC-053):
    - Enforce the per-provider HTTPS allowlist at CALL time, not init
      time. Every invocation of the HTTP layer must pass through
      _validate_url() first. A compromised provider module cannot be
      coerced into calling the AWS metadata service or any other
      unauthorised host (SSRF defense).
    - Resolve the validated hostname through DNS and reject any result
      that maps to a private, loopback, link-local, reserved, or
      multicast address (169.254.169.254 being the canonical AWS
      metadata endpoint). This is the DEC-041 SSRF contract's second
      line of defense: even if a future typo widens the allowlist to a
      hostname with a dangling DNS record or an upstream DNS poisoning
      attack succeeds, the resolution check catches it before the
      HTTP request goes out.
    - Enforce the 8-second per-provider HTTP timeout via the
      _HTTP_TIMEOUT class attribute. Concrete providers MUST pass
      timeout=self._HTTP_TIMEOUT to every urllib3 request.
    - Cap every provider response at _MAX_RESPONSE_BYTES (2 MiB) via
      _fetch_capped() so a malicious upstream cannot blow Lambda
      memory with a multi-GB payload before the 8-second timeout
      kicks in. EUR-Lex XML parsing is particularly sensitive because
      stdlib xml.etree.ElementTree is not robust against maliciously-
      constructed XML; the byte cap is the primary defense.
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

import ipaddress
import logging
import socket
from abc import ABC, abstractmethod
from urllib.parse import urlsplit

from .types import ExternalResult

logger = logging.getLogger(__name__)


class AllowlistViolation(ValueError):
    """
    Raised when a provider tries to make an HTTP call to a URL that
    is not in its _ALLOWED_HOSTS allowlist, or when the URL fails any
    of the other hard checks (non-HTTPS, userinfo present, fragment
    present, malformed, or DNS resolution to a private/loopback/link-
    local/reserved/multicast IP). The router catches this and logs it
    as a provider failure — the search as a whole continues with
    whatever other providers are still alive.
    """


class ProviderHttpError(Exception):
    """HTTP status >= 400 from a provider upstream. Caught inside
    the provider's search() and converted to an empty result list."""


class ProviderSizeExceeded(Exception):
    """Upstream response body exceeded _MAX_RESPONSE_BYTES. Caught
    inside the provider's search() and converted to an empty result
    list. Logged at WARNING — a response this large is either a bug
    upstream or a malicious actor trying to exhaust Lambda memory."""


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

    # Hard per-provider response body cap. A malicious or misbehaving
    # upstream that returns a multi-GB response would blow Lambda
    # memory before the 8s timeout fires. 2 MiB is comfortably larger
    # than any legitimate case-law or legislation search response
    # (rerank threshold is 5 results with ~2 KB snippets) while small
    # enough to fit inside the 128-MB Lambda memory budget without
    # GC churn. See P0 audit fix for P1-3 (Security S04).
    _MAX_RESPONSE_BYTES: int = 2 * 1024 * 1024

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
            6. DNS resolution for the host MUST NOT yield any private,
               loopback, link-local, reserved, or multicast address.
               This closes the DEC-041 SSRF gap caught by the audit:
               an allowlisted hostname whose DNS record now points at
               169.254.169.254 (AWS metadata service) or 10.x.x.x or
               127.0.0.1 would otherwise be a free path into the
               Lambda's IAM credentials. ALL addresses in the resolver
               result set must be public — if any one is private, the
               whole URL is rejected. This is stricter than "first
               address wins" because DNS rebinding against TOCTOU can
               shuffle the order between validation and connect.

        Residual risk:
            DNS rebinding between validation and the actual HTTP
            connect is still possible when the upstream resolver has a
            very short TTL (seconds). We accept this residual at the
            Python layer because DEC-044 (infra egress allowlist on
            the Security Group + NAT Gateway) is the defense-in-depth
            backstop: the kernel's connect() call will be blocked by
            the egress rule even if the DNS answer has flipped between
            our getaddrinfo() and urllib3's resolution. If either
            layer breaks the other still stops a compromised provider
            from reaching the metadata service.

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
        host_lower = host.lower()
        if host_lower not in cls._ALLOWED_HOSTS:
            raise AllowlistViolation(
                f"Host {host!r} not in allowlist for provider "
                f"{cls._PROVIDER_NAME!r}: {url!r}"
            )

        # DNS resolution + private-IP rejection. This is the second
        # line of defense per the P0-1 audit finding.
        try:
            addrinfo = socket.getaddrinfo(host_lower, None)
        except socket.gaierror as e:
            raise AllowlistViolation(
                f"DNS resolution failed for {host_lower}: {e}"
            ) from e

        for family, _type, _proto, _canonname, sockaddr in addrinfo:
            if not sockaddr:
                continue
            addr_str = sockaddr[0]
            try:
                ip = ipaddress.ip_address(addr_str)
            except ValueError:
                # Unexpected address string — skip rather than treat
                # as an unknown, but log it for ops visibility.
                logger.warning(
                    "DNS resolution for %s returned unparseable "
                    "address %r — skipping",
                    host_lower, addr_str,
                )
                continue
            if (
                ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_reserved
                or ip.is_multicast
                or ip.is_unspecified
            ):
                if ip.is_loopback:
                    category = "loopback"
                elif ip.is_link_local:
                    category = "link-local"
                elif ip.is_private:
                    category = "private"
                elif ip.is_multicast:
                    category = "multicast"
                elif ip.is_unspecified:
                    category = "unspecified"
                else:
                    category = "reserved"
                raise AllowlistViolation(
                    f"Host {host_lower} resolves to disallowed IP "
                    f"{ip} ({category}). Refusing to connect — "
                    f"SSRF defense (DEC-041)."
                )

    def _fetch_capped(
        self, url: str, headers: dict | None = None
    ) -> bytes:
        """
        Perform a bounded-size HTTPS GET against ``url`` and return the
        raw response bytes.

        Semantics:
            - _validate_url(url) runs first. AllowlistViolation
              propagates up to the caller (provider's search()), which
              catches it and returns [].
            - Response body is read with an explicit size cap at
              ``self._MAX_RESPONSE_BYTES + 1`` so oversize responses
              are cut short before Lambda memory is exhausted. A
              strict > comparison raises ProviderSizeExceeded.
            - HTTP status >= 400 raises ProviderHttpError.
            - Redirects are NOT followed (DEC-041: a 302 could be
              used to smuggle a different host into the request
              chain; provider code must construct URLs explicitly).
            - Uses ``preload_content=False`` + ``response.read(N)``
              so the cap is enforced at the byte level, not by
              accumulating the full body first.
            - On any transport failure (connection reset, TLS error,
              socket timeout) the underlying exception propagates.

        Concrete providers catch ProviderHttpError, ProviderSizeExceeded,
        and any generic Exception from this method in their search()
        try/except and return [] with a WARNING log line.
        """
        self._validate_url(url)
        response = self._http.request(
            "GET",
            url,
            headers=headers or {},
            timeout=self._HTTP_TIMEOUT,
            redirect=False,
            preload_content=False,
        )
        try:
            status = getattr(response, "status", None)
            # Cycle-2 P1-3 (S16): reject anything that is not a 2xx
            # success. An earlier fix cycle loosened this to >= 400
            # on the theory that 3xx would be parsed as garbage and
            # fail harmlessly downstream, but that still leaks a
            # DNS-valid non-2xx response into whatever JSON/XML parser
            # the provider uses and wastes cycles for no semantic
            # gain. With ``redirect=False`` set on the request, any
            # 3xx is unexpected per DEC-041 — providers MUST construct
            # explicit final URLs and never rely on upstream
            # redirect-following. Fail fast on status >= 300 so the
            # provider's try/except promotes it to the "failed"
            # structured signal.
            if status is None or status >= 300:
                raise ProviderHttpError(
                    f"HTTP {status} from {url}"
                )
            # Read up to cap + 1. If we get more than the cap we raise.
            raw = response.read(self._MAX_RESPONSE_BYTES + 1)
            if len(raw) > self._MAX_RESPONSE_BYTES:
                raise ProviderSizeExceeded(
                    f"Response exceeded {self._MAX_RESPONSE_BYTES} "
                    f"bytes from {url}"
                )
            return raw
        finally:
            try:
                response.release_conn()
            except Exception:
                # release_conn on a short-lived pool is best-effort.
                # Don't let a pool bookkeeping issue mask the real
                # response error.
                pass
