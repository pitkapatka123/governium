"""
P0-1 (Security S01) — DNS-based SSRF defense in
contract_agent/data/external/base.py::_validate_url.

The original DEC-041 implementation enforced HTTPS, exact-host
allowlist, no userinfo, no fragment. Audit finding S01 noted that
a compromised provider with a dangling DNS record, DNS rebinding,
or upstream DNS poisoning could still reach 169.254.169.254 (AWS
metadata) or other private/loopback/link-local addresses. The fix
resolves the URL host AFTER the allowlist check and rejects the
URL if ANY resolved address is not a public internet address.

These tests exercise the defense in isolation (not through a
provider's full search() flow) so each assertion is crisp and
directly maps to the audit finding.
"""
from __future__ import annotations

import socket
from unittest.mock import patch

import pytest

from contract_agent.data.external.base import (
    AllowlistViolation,
    ExternalSearchProvider,
)


class _TestProvider(ExternalSearchProvider):
    """Concrete subclass used only by these tests. We stuff the UK
    Caselaw host into the allowlist so real test URLs parse cleanly
    through every other check before we get to the DNS stage."""

    _PROVIDER_NAME = "test_provider"
    _ALLOWED_HOSTS = frozenset({"caselaw.nationalarchives.gov.uk"})

    def search(self, query, top_k=5):
        return []


def _public_addrinfo():
    """Shape of a public-IP getaddrinfo return value. Uses a real
    public CloudFront IP."""
    return [(
        socket.AF_INET, socket.SOCK_STREAM, 6, "",
        ("54.192.35.103", 0),
    )]


def _loopback_addrinfo():
    return [(
        socket.AF_INET, socket.SOCK_STREAM, 6, "",
        ("127.0.0.1", 0),
    )]


def _link_local_addrinfo():
    """169.254.169.254 is the AWS metadata endpoint — the canonical
    SSRF target. This MUST be rejected."""
    return [(
        socket.AF_INET, socket.SOCK_STREAM, 6, "",
        ("169.254.169.254", 0),
    )]


def _private_addrinfo():
    """RFC1918 10.0.0.1 — private network range."""
    return [(
        socket.AF_INET, socket.SOCK_STREAM, 6, "",
        ("10.0.0.1", 0),
    )]


def _mixed_addrinfo():
    """Mixed result set: one public address AND one loopback. This
    MUST still be rejected — DNS rebinding TOCTOU shuffles the
    order so 'first wins' is not safe."""
    return [
        (
            socket.AF_INET, socket.SOCK_STREAM, 6, "",
            ("54.192.35.103", 0),
        ),
        (
            socket.AF_INET, socket.SOCK_STREAM, 6, "",
            ("127.0.0.1", 0),
        ),
    ]


URL = "https://caselaw.nationalarchives.gov.uk/judgment/123"


class TestDnsSsrfDefense:
    """P0-1 audit fix — DEC-041 DNS resolution + private-IP rejection."""

    def test_public_ip_passes(self):
        """Hostname resolving to a public IP is accepted AND the DNS
        resolver is actually called. Cycle-2 T13: the spy on
        socket.getaddrinfo catches a gutted validator that early-
        returns before the SSRF defense runs. Without the call-count
        assertion, a regression that short-circuits on a hard-coded
        allowlisted host would still pass the positive control."""
        call_count = {"n": 0}
        real_public = _public_addrinfo()

        def _spying_getaddrinfo(host, *args, **kwargs):
            call_count["n"] += 1
            return real_public

        with patch(
            "contract_agent.data.external.base.socket.getaddrinfo",
            side_effect=_spying_getaddrinfo,
        ):
            # Should not raise.
            _TestProvider._validate_url(URL)

        assert call_count["n"] == 1, (
            "DNS resolution was not called — _validate_url may be "
            "early-returning before the SSRF check runs"
        )

    def test_loopback_ip_rejected(self):
        """127.0.0.1 / ::1 rejected with 'loopback' in the message."""
        with patch(
            "contract_agent.data.external.base.socket.getaddrinfo",
            return_value=_loopback_addrinfo(),
        ):
            with pytest.raises(AllowlistViolation) as exc:
                _TestProvider._validate_url(URL)
            assert "loopback" in str(exc.value).lower()

    def test_link_local_aws_metadata_rejected(self):
        """169.254.169.254 (AWS metadata endpoint) is REJECTED.
        This is the primary attack we're defending against — it was
        the gap flagged by audit finding S01."""
        with patch(
            "contract_agent.data.external.base.socket.getaddrinfo",
            return_value=_link_local_addrinfo(),
        ):
            with pytest.raises(AllowlistViolation) as exc:
                _TestProvider._validate_url(URL)
            assert "link-local" in str(exc.value).lower()

    def test_private_rfc1918_rejected(self):
        """RFC1918 10.x.x.x is rejected with 'private' in the message."""
        with patch(
            "contract_agent.data.external.base.socket.getaddrinfo",
            return_value=_private_addrinfo(),
        ):
            with pytest.raises(AllowlistViolation) as exc:
                _TestProvider._validate_url(URL)
            assert "private" in str(exc.value).lower()

    def test_dns_failure_raises_allowlist_violation(self):
        """A getaddrinfo failure (NXDOMAIN, SERVFAIL) surfaces as an
        AllowlistViolation, not a raw gaierror. This keeps the
        provider's try/except catching a single exception type."""
        with patch(
            "contract_agent.data.external.base.socket.getaddrinfo",
            side_effect=socket.gaierror("NXDOMAIN"),
        ):
            with pytest.raises(AllowlistViolation) as exc:
                _TestProvider._validate_url(URL)
            assert "dns resolution failed" in str(exc.value).lower()

    def test_mixed_public_and_loopback_rejected(self):
        """Mixed result set: if ANY resolved address is private/
        loopback/link-local, the whole URL is rejected. Defends
        against DNS rebinding TOCTOU reorder attacks that could
        otherwise sneak a private IP past a first-wins check."""
        with patch(
            "contract_agent.data.external.base.socket.getaddrinfo",
            return_value=_mixed_addrinfo(),
        ):
            with pytest.raises(AllowlistViolation) as exc:
                _TestProvider._validate_url(URL)
            # Message mentions the first disallowed category found
            # (loopback in this fixture).
            assert "loopback" in str(exc.value).lower()

    def test_non_allowlisted_host_rejected_before_dns(self):
        """Allowlist check still runs BEFORE DNS. A non-allowlisted
        host is rejected immediately — the resolver is never called.
        This keeps the behaviour deterministic: a typo'd URL doesn't
        depend on whether the network is reachable."""
        # Even with a would-be-public resolution, the allowlist check
        # rejects first.
        with patch(
            "contract_agent.data.external.base.socket.getaddrinfo",
            return_value=_public_addrinfo(),
        ) as mock_dns:
            with pytest.raises(AllowlistViolation) as exc:
                _TestProvider._validate_url("https://evil.example/x")
            assert "not in allowlist" in str(exc.value).lower()
            # DNS resolver was never consulted for the rejected host.
            assert mock_dns.call_count == 0
