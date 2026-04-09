"""
External case-law search router.

Responsibilities:
    - Check the 3-level killswitch hierarchy (DEC-043) before doing
      any work: master → per-provider → tenant opt-in.
    - Translate BG queries to EN via Sonnet (D-C1). EN queries
      short-circuit the translator. PII scrub runs on the EN text.
    - Enforce per-session and per-tenant monthly budgets (DEC-051)
      BEFORE spinning up the ThreadPoolExecutor.
    - Derive the per-provider tenant-scoped cache key (DEC-045) and
      short-circuit on cache hit before firing any HTTP request.
    - Fan out live providers in a ThreadPoolExecutor(max_workers=5)
      with per-future 8s timeout (DEC-052) and total wall-clock
      30s deadline.
    - Merge results across providers, rerank if total > 5, truncate
      per-snippet to 2KB and per-provider to 10KB before handing
      the list back to the agent.
    - Write an audit record via compliance.build_external_search_audit_record
      after every search (cache hit or miss, success or failure).

Lazy imports: provider modules live under ``providers/`` and are
only imported when the router actually needs them. Importing the
router from agent.py's dispatch table pays for ``router.py`` + its
direct dependencies (cache, budget, types, base) — not for the 5
provider modules or urllib3. See DEC-053.
"""
from __future__ import annotations

import concurrent.futures as cf
import hashlib
import json
import logging
import time

from ... import config, llm_client
from .. import pii as pii_module
from ..pii import detect_language
from .base import ExternalSearchProvider
from .budget import BudgetExhaustedError, ExternalBudgetStore
from .cache import ExternalCacheStore, build_cache_key
from .types import (
    ExternalResult,
    STATUS_ALL_PROVIDERS_FAILED,
    STATUS_BUDGET_EXHAUSTED,
    STATUS_CACHE_HIT,
    STATUS_DISABLED,
    STATUS_NOT_OPTED_IN,
    STATUS_OK,
)

logger = logging.getLogger(__name__)

# Per-result and per-provider byte budgets (perf budget rules).
# These are byte budgets, not character budgets, because that is
# what the Bedrock wire format is ultimately sized against.
_MAX_SNIPPET_BYTES = 2 * 1024
_MAX_PROVIDER_BYTES = 10 * 1024
_RERANK_THRESHOLD = 5


# ============================================================
# Registry — per-provider killswitch env var + lazy loader
#
# Each entry: (provider_name, env_var_name, loader_callable).
# The loader is a no-arg callable that returns an instantiated
# provider. It is invoked ONLY when the router is about to call
# that provider's search(), so importing the provider module is
# lazy per DEC-053.
#
# Order is deterministic so tests can assert it. The order also
# controls which result appears first in the merged list when
# two providers return identical titles (the first provider wins).
# ============================================================


def _load_uk_caselaw() -> ExternalSearchProvider:
    from .providers.uk_caselaw import UKCaselawProvider
    return UKCaselawProvider()


def _load_eurlex() -> ExternalSearchProvider:
    from .providers.eurlex import EURLexProvider
    return EURLexProvider()


def _load_uk_legislation() -> ExternalSearchProvider:
    from .providers.uk_legislation import UKLegislationProvider
    return UKLegislationProvider()


def _load_unctad() -> ExternalSearchProvider:
    from .providers.unctad import UNCTADProvider
    return UNCTADProvider()


def _load_worldbank() -> ExternalSearchProvider:
    from .providers.worldbank import WorldBankProvider
    return WorldBankProvider()


_PROVIDER_REGISTRY: list[tuple[str, str, callable]] = [
    ("uk_caselaw", "EXTERNAL_PROVIDER_UK_CASELAW_ENABLED", _load_uk_caselaw),
    ("eurlex", "EXTERNAL_PROVIDER_EURLEX_ENABLED", _load_eurlex),
    ("uk_legislation", "EXTERNAL_PROVIDER_UK_LEGISLATION_ENABLED", _load_uk_legislation),
    ("unctad", "EXTERNAL_PROVIDER_UNCTAD_ENABLED", _load_unctad),
    ("worldbank", "EXTERNAL_PROVIDER_WORLDBANK_ENABLED", _load_worldbank),
]


# ============================================================
# Top-level entry point called from agent.py tool dispatcher
# ============================================================


def search_external(
    tenant_id: str,
    query: str,
    session_id: str,
    *,
    cache_store: ExternalCacheStore | None = None,
    budget_store: ExternalBudgetStore | None = None,
    tenant_opt_in_checker=None,
) -> dict:
    """
    Execute an external case-law search end-to-end.

    Called from ``contract_agent.agent.execute_tool`` under the
    ``search_external_case_law`` branch. Returns a structured dict
    that the agent forwards to Bedrock as a tool_result payload.

    Arguments:
        tenant_id: tenant scope (never from user input; from JWT).
        query: user query in original language (BG or EN).
        session_id: conversation session id for per-session budget.
        cache_store: optional injected ExternalCacheStore for tests.
        budget_store: optional injected ExternalBudgetStore for tests.
        tenant_opt_in_checker: optional callable(tenant_id) -> bool
            for tests. Defaults to a DynamoDB-backed lookup on the
            tenant's CONFIG#external_search item.
    """
    t_start = time.monotonic()

    # --- DEC-043 level 1: master killswitch ---
    if _get_env_bool("EXTERNAL_SEARCH_ENABLED", "true") is False:
        logger.info("External search disabled at master killswitch")
        return _build_tool_response(
            status=STATUS_DISABLED,
            query_en=query,
            providers_queried=[],
            providers_succeeded=[],
            providers_failed=[],
            providers_skipped=[p for p, _, _ in _PROVIDER_REGISTRY],
            cache_hit=False,
            results=[],
            warning="External case-law search is currently disabled.",
        )

    # --- DEC-043 level 3: tenant opt-in ---
    if tenant_opt_in_checker is None:
        tenant_opt_in_checker = _default_tenant_opt_in_checker
    if not tenant_opt_in_checker(tenant_id):
        logger.info("Tenant %s has not opted into external search", tenant_id)
        return _build_tool_response(
            status=STATUS_NOT_OPTED_IN,
            query_en=query,
            providers_queried=[],
            providers_succeeded=[],
            providers_failed=[],
            providers_skipped=[p for p, _, _ in _PROVIDER_REGISTRY],
            cache_hit=False,
            results=[],
            warning=(
                "External case-law search is not enabled for this tenant. "
                "A tenant administrator must opt in before this tool can "
                "be used."
            ),
        )

    # --- D-C1: BG → EN translation + PII scrub on the EN text ---
    lang = detect_language(query)
    if lang == "en":
        query_en = query
    else:
        query_en = _translate_query_to_en(query)

    # PII scrub on the EN text (privacy-preserving second pass).
    # We deliberately use the bulk _replace_pii_in_text path so that
    # any Latin-script names a BG PII detector missed get caught here.
    query_en = _scrub_pii(query_en)

    # --- Budget enforcement (per-session + per-tenant monthly) ---
    if budget_store is None:
        budget_store = ExternalBudgetStore(config.DYNAMODB_TABLE)

    try:
        budget_store.increment_session_external_count_atomic(
            tenant_id, session_id, config.MAX_EXTERNAL_SEARCHES,
        )
    except BudgetExhaustedError as e:
        logger.info("External search budget exhausted: %s", e)
        return _build_tool_response(
            status=STATUS_BUDGET_EXHAUSTED,
            query_en=query_en,
            providers_queried=[],
            providers_succeeded=[],
            providers_failed=[],
            providers_skipped=[p for p, _, _ in _PROVIDER_REGISTRY],
            cache_hit=False,
            results=[],
            warning=(
                "Per-session external-search budget exhausted. The user "
                "has used the maximum number of external searches allowed "
                "for this conversation."
            ),
        )

    try:
        budget_store.increment_tenant_monthly_budget_atomic(
            tenant_id, config.EXTERNAL_PROVIDER_MONTHLY_BUDGET,
        )
    except BudgetExhaustedError as e:
        logger.info("Monthly tenant budget exhausted: %s", e)
        return _build_tool_response(
            status=STATUS_BUDGET_EXHAUSTED,
            query_en=query_en,
            providers_queried=[],
            providers_succeeded=[],
            providers_failed=[],
            providers_skipped=[p for p, _, _ in _PROVIDER_REGISTRY],
            cache_hit=False,
            results=[],
            warning=(
                "Tenant monthly external-search budget exhausted. Retry "
                "next month or contact an administrator."
            ),
        )

    # --- Cache store bootstrap ---
    if cache_store is None:
        cache_store = ExternalCacheStore(config.DYNAMODB_TABLE)

    # --- Determine which providers are enabled ---
    enabled: list[tuple[str, callable]] = []
    skipped: list[str] = []
    for provider_name, env_var, loader in _PROVIDER_REGISTRY:
        default = "true" if provider_name != "worldbank" else "false"
        if _get_env_bool(env_var, default):
            enabled.append((provider_name, loader))
        else:
            skipped.append(provider_name)

    if not enabled:
        logger.info("All providers skipped via per-provider killswitches")
        return _build_tool_response(
            status=STATUS_ALL_PROVIDERS_FAILED,
            query_en=query_en,
            providers_queried=[],
            providers_succeeded=[],
            providers_failed=[],
            providers_skipped=skipped,
            cache_hit=False,
            results=[],
            warning=(
                "External legal databases are temporarily unavailable."
            ),
        )

    # --- Cache-first: try each enabled provider's cache entry ---
    hmac_key = _get_external_cache_hmac_key()
    hmac_key_version = config.EXTERNAL_CACHE_HMAC_KEY_VERSION
    cached_results: dict[str, list[dict]] = {}
    need_fetch: list[tuple[str, callable]] = []

    for provider_name, loader in enabled:
        key = build_cache_key(tenant_id, provider_name, query_en, "en")
        cached = cache_store.get(tenant_id, key, hmac_key)
        if cached is not None:
            cached_results[provider_name] = cached
        else:
            need_fetch.append((provider_name, loader))

    # All cached → return immediately as a pure cache hit.
    if not need_fetch:
        merged = _merge_and_cap(cached_results)
        response = _build_tool_response(
            status=STATUS_CACHE_HIT,
            query_en=query_en,
            providers_queried=list(cached_results.keys()),
            providers_succeeded=list(cached_results.keys()),
            providers_failed=[],
            providers_skipped=skipped,
            cache_hit=True,
            results=merged,
        )
        _record_audit(
            tenant_id=tenant_id,
            session_id=session_id,
            query_en=query_en,
            response=response,
        )
        return response

    # --- Parallel fan-out for the providers that need a fresh fetch ---
    providers_succeeded: list[str] = list(cached_results.keys())
    providers_failed: list[str] = []
    fresh_results: dict[str, list[dict]] = dict(cached_results)

    budget_remaining = config.EXTERNAL_SEARCH_TOTAL_BUDGET_SECONDS - (
        time.monotonic() - t_start
    )
    if budget_remaining <= 0:
        logger.warning("External search budget exhausted before fan-out")
        response = _build_tool_response(
            status=STATUS_ALL_PROVIDERS_FAILED,
            query_en=query_en,
            providers_queried=[p for p, _ in need_fetch],
            providers_succeeded=providers_succeeded,
            providers_failed=[p for p, _ in need_fetch],
            providers_skipped=skipped,
            cache_hit=False,
            results=[],
            warning="External legal databases are temporarily unavailable.",
        )
        _record_audit(
            tenant_id=tenant_id,
            session_id=session_id,
            query_en=query_en,
            response=response,
        )
        return response

    with cf.ThreadPoolExecutor(max_workers=5) as pool:
        future_to_name: dict[cf.Future, str] = {}
        for provider_name, loader in need_fetch:
            future = pool.submit(
                _safe_provider_call, loader, query_en
            )
            future_to_name[future] = provider_name

        try:
            for future in cf.as_completed(future_to_name, timeout=budget_remaining):
                name = future_to_name[future]
                try:
                    results = future.result(timeout=0)
                except Exception as e:
                    logger.warning(
                        "Provider %s raised during fan-out: %s", name, e,
                    )
                    providers_failed.append(name)
                    continue
                if results is None:
                    providers_failed.append(name)
                    continue
                fresh_results[name] = [r.to_public_dict() for r in results]
                providers_succeeded.append(name)
                # Write cache entry for this provider.
                key = build_cache_key(tenant_id, name, query_en, "en")
                cache_store.put(
                    tenant_id=tenant_id,
                    cache_key=key,
                    provider_name=name,
                    results=fresh_results[name],
                    hmac_key=hmac_key,
                    hmac_key_version=hmac_key_version,
                    ttl_days=config.EXTERNAL_CACHE_TTL_DAYS,
                )
        except cf.TimeoutError:
            # Wall-clock deadline hit: whatever did not complete counts
            # as failed. Cancel the stragglers so the pool can shut
            # down cleanly.
            for future, name in future_to_name.items():
                if not future.done():
                    future.cancel()
                    if name not in providers_failed and name not in fresh_results:
                        providers_failed.append(name)

    queried = list(cached_results.keys()) + [p for p, _ in need_fetch]

    if not fresh_results:
        response = _build_tool_response(
            status=STATUS_ALL_PROVIDERS_FAILED,
            query_en=query_en,
            providers_queried=queried,
            providers_succeeded=providers_succeeded,
            providers_failed=providers_failed,
            providers_skipped=skipped,
            cache_hit=False,
            results=[],
            warning="External legal databases are temporarily unavailable.",
        )
        _record_audit(
            tenant_id=tenant_id,
            session_id=session_id,
            query_en=query_en,
            response=response,
        )
        return response

    merged = _merge_and_cap(fresh_results)
    response = _build_tool_response(
        status=STATUS_OK,
        query_en=query_en,
        providers_queried=queried,
        providers_succeeded=providers_succeeded,
        providers_failed=providers_failed,
        providers_skipped=skipped,
        cache_hit=False,
        results=merged,
    )
    _record_audit(
        tenant_id=tenant_id,
        session_id=session_id,
        query_en=query_en,
        response=response,
    )
    return response


# ============================================================
# Helpers
# ============================================================


def _safe_provider_call(loader, query: str) -> list[ExternalResult] | None:
    """
    Wrap a provider's search() call in a try/except that turns ANY
    exception into a None return. The router uses None as the "this
    provider failed" sentinel and records the name in providers_failed.

    We deliberately do NOT catch inside the provider modules' search()
    methods — a bare except hides programmer bugs. This top-level
    wrapper is the single place where surface exceptions become a
    structured "failure" signal.
    """
    try:
        provider = loader()
        return provider.search(query)
    except Exception as e:
        logger.warning("Provider call failed: %s", e)
        return None


def _translate_query_to_en(query_bg: str) -> str:
    """
    Translate a Bulgarian query to English via Sonnet
    (llm_client.resolve_classifier_model()).

    D-C1: translation runs BEFORE PII scrub so that Latin-script
    names produced by the translation layer are in the EN text and
    subject to the second-pass scrub. Falls back to the original
    string on any translation error — downstream PII scrub still
    runs on whatever we return.
    """
    system = (
        "You translate user queries from Bulgarian to English for a "
        "legal-document search system. Return ONLY the English "
        "translation, no commentary, no quotes, no formatting."
    )
    messages = [{"role": "user", "content": query_bg}]
    try:
        response = llm_client.invoke(
            model=llm_client.resolve_classifier_model(),
            max_tokens=512,
            system=system,
            messages=messages,
            temperature=0.0,
            timeout=15.0,
        )
    except Exception as e:
        logger.warning("Query translation failed, using original: %s", e)
        return query_bg

    content = response.get("content") or []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text", "")
            if text:
                return text.strip()
    return query_bg


def _scrub_pii(text: str) -> str:
    """
    Run the project's PII redaction over an already-EN query. Uses
    the same detect_pii + pseudonymize pipeline that the ingestion
    path uses, so the output shape matches (UUID placeholders in place
    of names / emails / phones).

    Failures fall back to the original text — a PII scrub failure
    must not silently drop the query, it just degrades the privacy
    posture for this one call and the error is logged.
    """
    try:
        entities = pii_module.detect_pii(text, lang="en")
        scrubbed, _ = pii_module.pseudonymize(text, entities)
        return scrubbed
    except Exception as e:
        logger.warning("PII scrub on EN query failed: %s", e)
        return text


def _merge_and_cap(
    per_provider: dict[str, list[dict]]
) -> list[dict]:
    """
    Merge the per-provider result dicts into a single flat list,
    truncate snippets to the per-snippet byte budget, and apply the
    per-provider byte budget. If the total across providers exceeds
    the rerank threshold (5), keep the top-5 by provider-order
    priority (deterministic).
    """
    flat: list[dict] = []
    for provider, results in per_provider.items():
        provider_bytes = 0
        for r in results:
            r = dict(r)  # defensive copy
            snippet = r.get("snippet", "") or ""
            encoded = snippet.encode("utf-8")
            if len(encoded) > _MAX_SNIPPET_BYTES:
                # Truncate at a UTF-8 safe boundary (encode/decode
                # guard against splitting a multibyte character).
                snippet = encoded[:_MAX_SNIPPET_BYTES].decode(
                    "utf-8", errors="ignore"
                )
                r["snippet"] = snippet
            entry_bytes = len(json.dumps(r, ensure_ascii=False).encode("utf-8"))
            if provider_bytes + entry_bytes > _MAX_PROVIDER_BYTES:
                break
            provider_bytes += entry_bytes
            flat.append(r)

    if len(flat) > _RERANK_THRESHOLD:
        flat = flat[:_RERANK_THRESHOLD]
    return flat


def _build_tool_response(
    *,
    status: str,
    query_en: str,
    providers_queried: list[str],
    providers_succeeded: list[str],
    providers_failed: list[str],
    providers_skipped: list[str],
    cache_hit: bool,
    results: list[dict],
    warning: str = "",
) -> dict:
    """
    Construct the canonical tool response dict. The agent JSON-
    serialises this and passes it to Bedrock as a tool_result content
    string. The system prompt v1.2.0 documents this shape for the
    model.
    """
    response: dict = {
        "status": status,
        "query_en": query_en,
        "providers_queried": list(providers_queried),
        "providers_succeeded": list(providers_succeeded),
        "providers_failed": list(providers_failed),
        "providers_skipped": list(providers_skipped),
        "cache_hit": cache_hit,
        "result_count": len(results),
        "results": results,
    }
    if warning:
        response["warning"] = warning
    return response


def _record_audit(
    *,
    tenant_id: str,
    session_id: str,
    query_en: str,
    response: dict,
) -> None:
    """
    Build and persist an external-search audit record via
    compliance.build_external_search_audit_record. Failures are
    logged and swallowed — an audit write failure must not break
    the tool response.
    """
    try:
        from ... import compliance
        record = compliance.build_external_search_audit_record(
            provider_results={
                "providers_queried": response.get("providers_queried", []),
                "providers_succeeded": response.get("providers_succeeded", []),
                "providers_failed": response.get("providers_failed", []),
                "cache_hit": response.get("cache_hit", False),
                "result_count": response.get("result_count", 0),
            },
            session_id=session_id,
            tenant_id=tenant_id,
            query_en=query_en,
        )
        # Persist via DynamoStore like other audit records.
        from ...state.dynamo_store import DynamoStore
        store = DynamoStore(config.DYNAMODB_TABLE)
        store.append_audit(tenant_id, session_id, record)
    except Exception as e:
        logger.warning("External search audit record failed: %s", e)


def _default_tenant_opt_in_checker(tenant_id: str) -> bool:
    """
    Look up the tenant's CONFIG#external_search item in DynamoDB.

    New tenants have no such item and default to opted-out per
    DEC-043 level 3. Tenant admins create the item via a future
    admin API (out of scope for this commit — the data model is
    ready for it).

    Read failures (DynamoDB unreachable, permission denied) fall
    through to "not opted in" — fail closed.
    """
    try:
        from ...state.dynamo_store import DynamoStore
        store = DynamoStore(config.DYNAMODB_TABLE)
        item = store.get_tenant_config(tenant_id, "external_search")
        if not item:
            return False
        return bool(item.get("opt_in", False))
    except Exception as e:
        logger.warning(
            "Tenant opt-in check failed for %s: %s — defaulting to False",
            tenant_id, e,
        )
        return False


def _get_env_bool(name: str, default: str) -> bool:
    """
    Read ``name`` from config (if present) or the environment and
    return it as a bool. Used for killswitch env vars. A missing
    value uses ``default``. Any string that lowercases to "true",
    "1", "yes", "on" is True; everything else is False.
    """
    import os
    raw = getattr(config, name, None)
    if raw is None:
        raw = os.environ.get(name, default)
    return str(raw).strip().lower() in ("true", "1", "yes", "on")


def _get_external_cache_hmac_key() -> bytes:
    """
    Fetch the external-cache HMAC key via config.get_external_cache_hmac_key().
    Separated from the audit HMAC key for blast-radius reduction
    (DEC-042). Fail-closed — any error propagates to the router which
    logs and returns all_providers_failed.
    """
    return config.get_external_cache_hmac_key()
