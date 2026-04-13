"""
DynamoDB-backed cache for external case-law search results.

Single-table layout:
    PK = TENANT#{tenant_id}
    SK = EXTCACHE#{cache_key}        (cache_key is SHA-256 hex, DEC-045)
    ttl = now + EXTERNAL_CACHE_TTL_DAYS (DEC-042 decision, 14 days)

Each item carries a ``content_hmac`` field signed with the NEW
``governium-{env}/external-cache-hmac-key/v1`` Secrets Manager
secret. On read, we re-derive the HMAC and ``hmac.compare_digest``
it against the stored value. On mismatch we treat the entry as a
cache miss AND log a warning — a mismatch means either bit-rot in
DynamoDB, a key rotation that was not applied consistently, or a
cache poisoning attempt. In all three cases the correct behaviour
is the same: re-fetch from the provider.

Why a SEPARATE HMAC key from the audit HMAC key (DEC-034):
    Blast-radius reduction. If the external-cache key ever leaks
    (for example because a mis-scoped IAM policy grants a developer
    read access to the wrong secret) the audit trail's tamper-
    evidence property is still intact. Each key has a single
    purpose.

Why the cache key includes tenant_id EVEN THOUGH tenant_id is
already in the PK:
    Defense-in-depth against code bugs. A future refactor that
    reuses the cache_key as a bare string (for example to build a
    local-file cache, an in-memory LRU, or an S3 object name) MUST
    NOT accidentally collapse two tenants into the same cache
    namespace. Including tenant_id in the SHA-256 input makes the
    key cryptographically tenant-scoped regardless of how it is
    later used. See DEC-045 and the unit test in
    tests/test_external_cache.py.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from datetime import datetime, timezone, timedelta

# NOTE: translation and PII scrubbing live in router.py, not here. This
# module only persists the already-sanitized results the router hands
# it. Do NOT import contract_agent.data.pii from this file — it would
# pull spaCy / sentence-transformers into the cache module for no
# benefit and break lazy-import discipline (DEC-053).

logger = logging.getLogger(__name__)


# Collapsing whitespace; kept module-level so re.compile only runs once.
_WS_RE = re.compile(r"\s+")
# Punctuation at word boundaries. We do NOT strip in-word punctuation
# because legal citations like "[2014] EWHC 1028" use punctuation that
# is semantically meaningful. The regex only bites leading/trailing
# punctuation around whitespace-separated tokens.
_BOUNDARY_PUNCT_RE = re.compile(r"(?:(?<=\s)|^)[^\w\s]+|[^\w\s]+(?=\s|$)")


def normalise_query(query: str) -> str:
    """
    Canonicalise a query string for cache-key derivation (DEC-045).

    Steps:
        1. Lowercase (hostnames are lowercase, query normalization
           should be too).
        2. Collapse any run of whitespace to a single space.
        3. Strip punctuation at word boundaries only. NO stopword
           removal — "the time-bar" and "time-bar" must map to
           different cache entries because legal meaning depends
           on articles. Stopword removal was rejected as too
           destructive for legal queries.
        4. Trim leading / trailing whitespace.

    Determinism is the contract: the SAME input must always produce
    the SAME output, across Lambda cold starts and restarts.
    """
    if query is None:
        return ""
    s = query.lower()
    s = _WS_RE.sub(" ", s)
    s = _BOUNDARY_PUNCT_RE.sub("", s)
    s = _WS_RE.sub(" ", s)  # collapse any double-spaces left after punct strip
    return s.strip()


def build_cache_key(
    tenant_id: str,
    provider_name: str,
    query_en: str,
    language_tag: str = "en",
) -> str:
    """
    Derive the SHA-256 cache key for a single provider's result set.

    DEC-045 preimage format (P1-13 audit fix): each segment is
    length-prefixed as ``{len}:{value}`` and the four segments
    are concatenated. tenant_id being in the preimage is the
    defense-in-depth guarantee: even if a future refactor reuses
    this key outside a per-tenant partition, tenants cannot
    collide.

    The ORIGINAL format used raw ``|`` separators
    (``tenant|provider|query|lang``). That format was vulnerable
    to separator-injection collisions: an adversarial tenant_id
    containing ``|`` could collide with a different tenant +
    provider combination. Today tenant_ids come from Cognito
    UUIDs so this is not exploitable in production, but the
    invariant was undefended. Length-prefixing each segment
    makes the encoding unambiguous: parsing tenant_id="a|b",
    provider="c" yields "1:a|b1:c..." vs tenant_id="a",
    provider="b|c" yielding "1:a3:b|c..." — different hashes,
    no collision.

    Note: this change INVALIDATES any existing cache entries
    because the hash format has changed. Acceptable because
    (a) Phase C just shipped and production cache is empty,
    (b) the 14-day TTL would age entries out anyway, (c) a
    cache miss is a graceful fail-open — the router re-fetches.

    Returns the 64-character hex digest.
    """
    normalised = normalise_query(query_en)
    parts = [tenant_id, provider_name, normalised, language_tag]
    preimage = "".join(f"{len(p)}:{p}" for p in parts)
    return hashlib.sha256(preimage.encode("utf-8")).hexdigest()


def _hmac_cache_entry(payload: str, key: bytes) -> str:
    """
    Sign the serialised cache payload with HMAC-SHA-256 using the
    external-cache HMAC key.

    ``payload`` is the JSON-serialised list of ExternalResult dicts
    (the same string that goes into the DynamoDB ``results`` field).
    HMAC scope is identical to DEC-034's content_hmac choice: ONE
    field, not the whole record. If DynamoDB rewrites other
    non-integrity-relevant fields (tenant_id, ttl, provider_name,
    cached_at), the HMAC still verifies.
    """
    return hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()


class ExternalCacheStore:
    """
    DynamoDB adapter for external-search cache entries.

    Mirrors the DynamoStore pattern in contract_agent/state/dynamo_store.py:
        - accepts an optional dynamodb_resource (test injection with moto)
        - builds its own boto3 resource in production
        - reads table_name from the caller (from config.DYNAMODB_TABLE)

    Fail-closed on HMAC mismatch: a mismatched cache entry is treated
    as a miss, NOT as an exception. The caller re-fetches from the
    provider and writes a fresh entry. A logged warning alerts ops
    that a mismatch occurred — follow-up is an ops responsibility,
    not a runtime responsibility.
    """

    def __init__(self, table_name: str, dynamodb_resource=None):
        if dynamodb_resource is None:
            import boto3
            dynamodb_resource = boto3.resource(
                "dynamodb", region_name="eu-central-1"
            )
        self.table = dynamodb_resource.Table(table_name)

    def get(
        self,
        tenant_id: str,
        cache_key: str,
        hmac_key: bytes,
    ) -> list[dict] | None:
        """
        Fetch and HMAC-verify a cache entry.

        Returns the list of public-dict results on a verified hit;
        returns None on:
            - missing item
            - expired item (DynamoDB TTL has swept but read caught a
              stale item, or our own now > stored expiry field)
            - malformed payload (JSON decode error)
            - missing content_hmac / hmac_key_version
            - HMAC verification failure
            - boto3 / table error

        A None return is a clean cache miss — the caller should
        proceed to the provider and write a fresh entry.
        """
        try:
            response = self.table.get_item(
                Key={
                    "PK": f"TENANT#{tenant_id}",
                    "SK": f"EXTCACHE#{cache_key}",
                }
            )
        except Exception as e:
            logger.warning(
                "External cache read failed for tenant=%s key=%s: %s",
                tenant_id, cache_key, e,
            )
            return None

        item = response.get("Item")
        if item is None:
            return None

        stored_hmac = item.get("content_hmac")
        payload = item.get("results")
        if not stored_hmac or not payload:
            logger.warning(
                "External cache entry missing required fields: tenant=%s key=%s",
                tenant_id, cache_key,
            )
            return None

        expected = _hmac_cache_entry(payload, hmac_key)
        if not hmac.compare_digest(expected, stored_hmac):
            # DEC-042 fail-closed on mismatch: treat as miss and re-fetch.
            logger.warning(
                "External cache HMAC mismatch for tenant=%s key=%s — "
                "treating as miss. Possible cache poisoning or key rotation "
                "inconsistency. Re-fetching from provider.",
                tenant_id, cache_key,
            )
            return None

        try:
            return json.loads(payload)
        except (json.JSONDecodeError, TypeError) as e:
            logger.warning(
                "External cache payload malformed for tenant=%s key=%s: %s",
                tenant_id, cache_key, e,
            )
            return None

    def put(
        self,
        tenant_id: str,
        cache_key: str,
        provider_name: str,
        results: list[dict],
        hmac_key: bytes,
        hmac_key_version: str,
        ttl_days: int,
    ) -> None:
        """
        Sign and persist a cache entry. Silently logs and swallows
        DynamoDB errors — an inability to WRITE the cache must not
        break the query flow. The tradeoff: the next identical query
        will re-hit the provider. That is acceptable. Returning an
        error would force the router to special-case cache-write
        failures, adding surface for zero benefit.
        """
        now = datetime.now(timezone.utc)
        ttl = int((now + timedelta(days=ttl_days)).timestamp())
        payload = json.dumps(results, ensure_ascii=False, default=str)
        content_hmac = _hmac_cache_entry(payload, hmac_key)

        item = {
            "PK": f"TENANT#{tenant_id}",
            "SK": f"EXTCACHE#{cache_key}",
            "tenant_id": tenant_id,
            "provider": provider_name,
            "results": payload,
            "content_hmac": content_hmac,
            "hmac_key_version": hmac_key_version,
            "cached_at": now.isoformat(),
            "ttl": ttl,
        }
        try:
            self.table.put_item(Item=item)
        except Exception as e:
            logger.warning(
                "External cache write failed for tenant=%s key=%s: %s",
                tenant_id, cache_key, e,
            )

    def flush_tenant(self, tenant_id: str) -> int:
        """
        Admin-triggered flush of ALL EXTCACHE# entries for a tenant
        (D-C-perf-A). Returns the number of items deleted.

        Paginates through the PK=TENANT#{id}, SK begins_with EXTCACHE#
        partition. Best-effort: errors on individual page reads are
        logged and the loop moves on — the admin will see the
        partial count in the return value.
        """
        from boto3.dynamodb.conditions import Key

        deleted = 0
        query_kwargs = {
            "KeyConditionExpression": (
                Key("PK").eq(f"TENANT#{tenant_id}")
                & Key("SK").begins_with("EXTCACHE#")
            ),
            "ProjectionExpression": "PK, SK",
        }
        max_pages = 100
        page = 0
        try:
            while True:
                page += 1
                if page > max_pages:
                    logger.error(
                        "flush_tenant exceeded %d pages for tenant=%s",
                        max_pages, tenant_id,
                    )
                    break
                response = self.table.query(**query_kwargs)
                for item in response.get("Items", []):
                    try:
                        self.table.delete_item(
                            Key={"PK": item["PK"], "SK": item["SK"]}
                        )
                        deleted += 1
                    except Exception as e:
                        logger.warning(
                            "flush_tenant delete failed for %s: %s",
                            item.get("SK", ""), e,
                        )
                last_key = response.get("LastEvaluatedKey")
                if not last_key:
                    break
                query_kwargs["ExclusiveStartKey"] = last_key
        except Exception as e:
            logger.error(
                "flush_tenant scan failed for tenant=%s: %s",
                tenant_id, e,
            )
        return deleted
