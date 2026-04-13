"""
EU AI Act (Regulation 2024/1689) Article 50 — Output Decorator.

Every AI-generated response must carry machine-readable disclosure metadata.
This module wraps agent output at the handler boundary so that:
  1. All API/Lambda responses include ai_disclosure (machine-readable)
  2. An audit record is produced for every generation event
  3. The marker is structural, not cosmetic — it cannot be stripped by UI

Audit-trail tamper evidence (compliance #8, #83):
  The audit record's content_hmac field is a keyed HMAC-SHA-256, NOT a
  plain hash. Plain SHA-256 only proves content integrity to anyone who
  has the content — anyone could recompute it after tampering. The HMAC
  uses a server-side secret (Secrets Manager / AUDIT_HMAC_KEY env var)
  so only the legitimate Lambda can produce a valid value. Verifiers
  call verify_audit_record() to detect tampering.

Usage:
    from contract_agent.compliance import decorate_output
    decorated = decorate_output(response_text)
"""

import hashlib
import hmac
from datetime import datetime, timezone

from . import config, llm_client

MARKER = "[AI-ASSISTED DOCUMENT]"
STANDARD = "EU-AI-ACT-ART50"
SCHEMA_VERSION = "1.0"


def decorate_output(content: str) -> dict:
    """
    Wrap AI-generated content with Art.50 disclosure metadata.
    Returns a dict with ai_disclosure block + original content.

    The model field is resolved per-provider at call time via
    llm_client.resolve_main_model() so the disclosure reflects the
    actually-invoked provider under the LLM_PROVIDER killswitch.
    """
    return {
        "ai_disclosure": {
            "marker": MARKER,
            "standard": STANDARD,
            "model": llm_client.resolve_main_model(),
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "version": SCHEMA_VERSION
        },
        "content": content
    }


def build_audit_record(content: str, session_id: str = "",
                       prompt_version: str = "", tier: str = "",
                       tools_called: list = None) -> dict:
    """
    Create a standalone audit log entry for persistence.
    Stored per-session so the trail survives conversation resets.

    Ref: Whitepaper Phase 2 task #8 — full SHA-256 + HMAC, session_id,
    model_version, prompt_version, tier, tools_called, hmac_key_version.
    10 fields total. The content_hmac field is a keyed HMAC-SHA-256
    (compliance #83), making tampering cryptographically detectable.
    hmac_key_version records which key signed the record so a future
    verifier can fetch the matching key after rotation.

    The model field is resolved per-provider via
    llm_client.resolve_main_model() so the audit record accurately
    labels which provider and model version produced the content,
    even when the LLM_PROVIDER killswitch flips to the dormant
    Anthropic SDK path.
    """
    return {
        "model": llm_client.resolve_main_model(),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "standard": STANDARD,
        "content_length": len(content),
        "content_hmac": _hmac_content(content),
        "hmac_key_version": config.AUDIT_HMAC_KEY_VERSION,
        "session_id": session_id,
        "prompt_version": prompt_version,
        "tier": tier,
        "tools_called": tools_called or [],
    }


def verify_audit_record(record: dict, original_content: str) -> bool:
    """
    Verify that an audit record was produced by the legitimate Lambda
    and has not been tampered with. This is the function a regulator,
    auditor, or internal compliance reviewer would call.

    The check:
      1. Read hmac_key_version from the record.
      2. Fetch the matching HMAC key from Secrets Manager (or local env).
      3. Re-derive HMAC-SHA-256 of the original content.
      4. Constant-time compare against the stored content_hmac.

    Returns True only if the recomputed HMAC matches the stored value
    bit-for-bit. Returns False on any mismatch — tampered content,
    tampered hmac, mismatched key version, missing fields.

    Raises RuntimeError only if the configured key version cannot be
    fetched at all (e.g. Secrets Manager unreachable). A wrong/missing
    version inside the record itself returns False, not raises — a
    regulator running this function should get a clear True/False
    answer for the common cases.

    TODO (Phase 5+): wire this into an admin CLI / API endpoint for
    on-demand verification by tenant admins and compliance reviewers.
    Out of scope for the current commit (#8/#83 fix).
    """
    stored_hmac = record.get("content_hmac")
    version = record.get("hmac_key_version")
    if not stored_hmac or not version:
        return False

    try:
        key = config.get_audit_hmac_key_for_version(version)
    except RuntimeError:
        # Key version unknown / unavailable: treat as verification failure,
        # not as a crash. The verifier's job is to give an honest answer.
        return False

    expected_hmac = hmac.new(
        key, original_content.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected_hmac, stored_hmac)


def _hmac_content(text: str) -> str:
    """Keyed HMAC-SHA-256 of the response content for tamper evidence.
    Ref: Compliance #83 — full 64-char digest, no truncation, server-side
    secret prevents post-hoc recomputation by an attacker."""
    key = config.get_audit_hmac_key()
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).hexdigest()


def build_external_search_audit_record(
    provider_results: dict,
    session_id: str,
    tenant_id: str,
    query_en: str = "",
) -> dict:
    """
    Build an audit record for a single external case-law search
    invocation (Phase C / DEC-046).

    This runs at the router's end — regardless of whether the search
    hit the cache, failed across all providers, or returned results.
    The purpose is tamper-evident evidence that a specific tenant, on
    a specific session, triggered an external-database query at a
    specific time with a specific normalized English query.

    HMAC scope note:
        query_content_hmac uses the AUDIT HMAC key (DEC-034), NOT
        the external-cache HMAC key (DEC-042). The two keys have
        different purposes: the audit key proves "Governium the
        Lambda produced this audit line", the cache key proves
        "the cache payload has not been tampered with". Conflating
        them collapses the blast-radius boundary.

    Model field resolution uses llm_client.resolve_main_model() for
    consistency with build_audit_record (DEC-039), so under the
    killswitch the record accurately names which provider was
    active when the external search fired.
    """
    normalized_query = (query_en or "").strip()
    return {
        "type": "external_search",
        # Cycle-2 P2-2 (R07): top-level status so downstream
        # consumers (regulator verifier, internal compliance UI)
        # don't have to reconstruct cache_hit + result_count +
        # providers_failed into a single status label. Defaults to
        # "unknown" if the caller built a provider_results dict
        # without one — backwards compatible with the existing
        # router paths which always forward response["status"].
        "status": provider_results.get("status", "unknown"),
        "model": llm_client.resolve_main_model(),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "standard": STANDARD,
        "session_id": session_id,
        "tenant_id": tenant_id,
        "providers_queried": list(provider_results.get("providers_queried", [])),
        "providers_succeeded": list(provider_results.get("providers_succeeded", [])),
        "providers_failed": list(provider_results.get("providers_failed", [])),
        "cache_hit": bool(provider_results.get("cache_hit", False)),
        "result_count": int(provider_results.get("result_count", 0) or 0),
        "query_content_hmac": _hmac_content(normalized_query),
        "hmac_key_version": config.AUDIT_HMAC_KEY_VERSION,
    }
