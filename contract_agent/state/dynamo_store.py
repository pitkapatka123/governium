# ============================================================
# DynamoDB-backed session/audit store for production Lambda runtime.
#
# Uses single-table design on governium-{env}-tenant-data.
# All operations are scoped by tenant_id — extracted from JWT by
# the Lambda Authorizer, passed down from handler. Tenant_id is
# NEVER derived from user input or request body (security invariant).
#
# Single-table design (PK/SK conventions):
#   Sessions: PK=TENANT#{tenant_id}, SK=SESSION#{session_id}
#   RBAC:     PK=TENANT#{tenant_id}, SK=CONFIG#rbac
#   Consent:  PK=TENANT#{tenant_id}, SK=CONSENT#design_{specialty}
#   Audit:    PK=TENANT#{tenant_id}, SK=AUDIT#{session_id}#{timestamp}
#
# WHY single-table: one table = one IAM policy, one backup config,
# one PITR setting, one encryption key. Multi-table designs multiply
# operational surface for zero benefit at this scale.
#
# WHY keep LocalStore alongside DynamoStore: local dev workflow.
# Developers run the agent without AWS credentials or a DynamoDB
# table. LocalStore gives them JSON files in local_data/.
# ============================================================

import json
import logging
from datetime import datetime, timezone, timedelta

logger = logging.getLogger(__name__)

# TTL durations (from whitepaper Section 9: Data Retention Policy)
#
# Sessions: 24h — conversation state is ephemeral, not a record of truth.
# Once a session expires, the engineer starts a fresh conversation.
#
# Audit records: 90 days — high-risk AI-generated legal documents require
# audit trail retention for compliance review and incident investigation.
SESSION_TTL_HOURS = 24
AUDIT_TTL_DAYS = 90

# External-search cache entries: 14 days (D-C-perf-A decision). Not 7
# (security hyper-cautious, too much re-fetching), not 30 (original spec,
# poison window too long). Attribute name "ttl" matches the existing
# convention shared with sessions and audit records.
EXTERNAL_CACHE_TTL_SECONDS = 14 * 86400


class DynamoStore:
    """DynamoDB-backed session/audit store for production Lambda runtime.

    Uses single-table design on governium-{env}-tenant-data.
    All operations are scoped by tenant_id — extracted from JWT by Lambda
    Authorizer, passed down from handler. Tenant_id is NEVER derived from
    user input or request body (security invariant).
    """

    def __init__(self, table_name, dynamodb_resource=None):
        """
        Args:
            table_name: DynamoDB table name (from config.DYNAMODB_TABLE).
            dynamodb_resource: Optional boto3 DynamoDB resource override.
                Used in tests with moto. In production, creates its own
                client with eu-central-1 region.
        """
        if dynamodb_resource is None:
            import boto3
            dynamodb_resource = boto3.resource("dynamodb", region_name="eu-central-1")
        self.table = dynamodb_resource.Table(table_name)

    def _serialize_content(self, content):
        """Convert SDK content blocks or strings to JSON-serializable format.
        Mirrors LocalStore._serialize_content for compatibility."""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            converted = []
            for block in content:
                if hasattr(block, "to_dict"):
                    converted.append(block.to_dict())
                elif isinstance(block, dict):
                    converted.append(block)
                else:
                    converted.append({"type": "text", "text": str(block)})
            return converted
        return str(content)

    def save_session(self, tenant_id, session_id, messages):
        """
        Save conversation messages for a tenant's session.

        PK=TENANT#{tenant_id}, SK=SESSION#{session_id}

        Messages are stored as a JSON string, NOT a native DynamoDB list.
        WHY: DynamoDB items have a 400KB limit. Anthropic message content
        blocks can be deeply nested (tool_use, tool_result, text blocks
        with long outputs). A native DynamoDB list adds marshalling overhead
        (~2x size) and hits the limit faster. JSON string = predictable
        size, easy deserialization.

        TTL: 24 hours from now (whitepaper Section 9).
        Sessions are ephemeral conversation state, not a record of truth.
        """
        now = datetime.now(timezone.utc)
        ttl = int((now + timedelta(hours=SESSION_TTL_HOURS)).timestamp())

        # Strip empty messages before persisting to prevent corrupt sessions
        # that cause Anthropic API 400 errors on replay.
        messages = [m for m in messages if m.get("content") not in ("", None, [])]

        clean = []
        for msg in messages:
            clean.append({
                "role": msg["role"],
                "content": self._serialize_content(msg.get("content", ""))
            })

        self.table.put_item(Item={
            "PK": f"TENANT#{tenant_id}",
            "SK": f"SESSION#{session_id}",
            "session_id": session_id,
            "messages": json.dumps(clean, ensure_ascii=False),
            "updated": now.isoformat(),
            "ttl": ttl,
        })

    def load_session(self, tenant_id, session_id):
        """
        Load conversation messages for a tenant's session.

        Returns empty list if session doesn't exist or deserialization fails.
        New conversations start empty — a missing session is normal, not an error.
        """
        try:
            response = self.table.get_item(Key={
                "PK": f"TENANT#{tenant_id}",
                "SK": f"SESSION#{session_id}",
            })
            item = response.get("Item")
            if item is None:
                return []
            return json.loads(item.get("messages", "[]"))
        except (json.JSONDecodeError, KeyError) as e:
            logger.warning(
                "Failed to deserialize session %s for tenant %s: %s",
                session_id, tenant_id, e,
            )
            return []

    def append_audit(self, tenant_id, session_id, record):
        """
        Append an Art.50 audit record for a tenant's session.

        PK=TENANT#{tenant_id}, SK=AUDIT#{session_id}#{timestamp}

        WHY microsecond timestamp in SK: a single request can generate
        multiple audit records (e.g., tool calls + final response).
        Microsecond precision avoids SK collisions while maintaining
        chronological sort order via lexicographic SK comparison.

        TTL: 90 days (whitepaper Section 9).
        High-risk AI-generated legal documents require extended audit
        trail retention for compliance review and incident investigation.

        Audit fields are stored as top-level DynamoDB attributes (not
        nested JSON) to enable future GSI queries on specific fields
        (e.g., model version, content hash).
        """
        now = datetime.now(timezone.utc)
        timestamp = now.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        ttl = int((now + timedelta(days=AUDIT_TTL_DAYS)).timestamp())

        item = {
            "PK": f"TENANT#{tenant_id}",
            "SK": f"AUDIT#{session_id}#{timestamp}",
            "session_id": session_id,
            "tenant_id": tenant_id,
            "ttl": ttl,
            **record,
        }

        self.table.put_item(Item=item)

    def get_session_audit_trail(self, tenant_id, session_id):
        """
        Query all audit records for a tenant's session, sorted chronologically.

        Uses SK begins_with AUDIT#{session_id}# to scope to a specific session.
        DynamoDB returns items sorted by SK ascending — since the timestamp is
        embedded in SK, lexicographic order = chronological order.
        """
        from boto3.dynamodb.conditions import Key

        response = self.table.query(
            KeyConditionExpression=(
                Key("PK").eq(f"TENANT#{tenant_id}")
                & Key("SK").begins_with(f"AUDIT#{session_id}#")
            ),
        )
        return response.get("Items", [])

    def delete_session(self, tenant_id, session_id):
        """
        Delete a session. Idempotent — no error if item doesn't exist.

        Needed for GDPR erasure flow (Phase 5): when a tenant requests
        data deletion, we must be able to remove specific sessions.
        DynamoDB DeleteItem is naturally idempotent — deleting a
        nonexistent item is a no-op, not an error.
        """
        self.table.delete_item(Key={
            "PK": f"TENANT#{tenant_id}",
            "SK": f"SESSION#{session_id}",
        })

    # ============================================================
    # Tenant configuration — RBAC, book context, onboarding
    # Ref: ADR #13 (config-driven RBAC), Whitepaper Section 10.4
    # ============================================================

    def get_tenant_config(self, tenant_id, config_key):
        """
        Read a tenant configuration item.

        PK=TENANT#{tenant_id}, SK=CONFIG#{config_key}

        Config keys:
          - rbac: RBAC permission matrix (ADR #13)
          - book_context: multi-book system prompt context (Section 10.4)

        Returns the config data dict, or None if not found.
        """
        try:
            response = self.table.get_item(Key={
                "PK": f"TENANT#{tenant_id}",
                "SK": f"CONFIG#{config_key}",
            })
            item = response.get("Item")
            if item is None:
                return None
            # Config data is stored as a JSON string in 'data' field
            data = item.get("data")
            if isinstance(data, str):
                return json.loads(data)
            return data
        except Exception as e:
            logger.warning(
                "Failed to read config %s for tenant %s: %s",
                config_key, tenant_id, e,
            )
            return None

    def save_tenant_config(self, tenant_id, config_key, config_data):
        """
        Write a tenant configuration item.

        Used during onboarding and by admin API. No TTL — config
        persists until explicitly updated or tenant is deleted.
        """
        now = datetime.now(timezone.utc)
        self.table.put_item(Item={
            "PK": f"TENANT#{tenant_id}",
            "SK": f"CONFIG#{config_key}",
            "data": json.dumps(config_data, ensure_ascii=False),
            "updated": now.isoformat(),
        })

    # ============================================================
    # Design document copyright consent — ЗАПСП Чл.18
    # Ref: Whitepaper Section 20, Phase 7 full workflow
    # Phase 2: manual consent records via admin API
    # ============================================================

    def get_design_consent(self, tenant_id, specialty):
        """
        Check if copyright consent exists for a design specialty.

        PK=TENANT#{tenant_id}, SK=CONSENT#design_{specialty}
        Specialties: arch, struct, mep, fire, vik, el, ovk

        Returns consent record dict or None.
        """
        try:
            response = self.table.get_item(Key={
                "PK": f"TENANT#{tenant_id}",
                "SK": f"CONSENT#design_{specialty}",
            })
            item = response.get("Item")
            return item if item else None
        except Exception as e:
            logger.warning(
                "Failed to read consent for tenant %s specialty %s: %s",
                tenant_id, specialty, e,
            )
            return None

    def save_design_consent(self, tenant_id, specialty, consent_data):
        """
        Create/update a design copyright consent record.

        consent_data fields (per Whitepaper Section 9.6):
          - consenting_party: name of copyright holder
          - specialty: arch|struct|mep|fire|vik|el|ovk
          - consent_date: ISO date
          - consent_reference: S3 path to signed PDF
          - consent_verified: boolean
          - verified_by: admin who verified
          - expiry_date: ISO date (consent expiry)
        """
        now = datetime.now(timezone.utc)
        item = {
            "PK": f"TENANT#{tenant_id}",
            "SK": f"CONSENT#design_{specialty}",
            "tenant_id": tenant_id,
            "specialty": specialty,
            "updated": now.isoformat(),
            **consent_data,
        }
        self.table.put_item(Item=item)

    # ============================================================
    # External case-law search — cache + budget CRUD (Phase C)
    # Ref: DEC-041..DEC-053. The shapes are documented in detail in
    # contract_agent/data/external/cache.py and budget.py. The
    # methods below are thin adapters that keep DynamoStore as the
    # single DynamoDB surface the handler layer deals with — the
    # router modules can also use their own ExternalCacheStore /
    # ExternalBudgetStore classes, this is just the equivalent surface
    # on DynamoStore so existing callers that already hold a
    # DynamoStore instance do not need a second adapter.
    # ============================================================

    def get_external_cache_entry(self, tenant_id, cache_key):
        """Low-level get for PK=TENANT#{id}, SK=EXTCACHE#{cache_key}.

        Returns the raw item dict or None. Does NOT verify HMAC — that
        is the responsibility of ExternalCacheStore which knows the
        key version and the verification contract."""
        try:
            response = self.table.get_item(Key={
                "PK": f"TENANT#{tenant_id}",
                "SK": f"EXTCACHE#{cache_key}",
            })
            return response.get("Item")
        except Exception as e:
            logger.warning(
                "External cache read failed for tenant=%s key=%s: %s",
                tenant_id, cache_key, e,
            )
            return None

    def put_external_cache_entry(
        self, tenant_id, cache_key, provider, results_json,
        content_hmac, hmac_key_version,
    ):
        """Low-level put for an external-cache item.

        ``results_json`` is a string; ``content_hmac`` is the hex digest
        signed by the external-cache HMAC key; ``hmac_key_version`` is
        the version stamp (currently "v1"). TTL is applied here using
        EXTERNAL_CACHE_TTL_SECONDS."""
        now = datetime.now(timezone.utc)
        ttl = int(now.timestamp()) + EXTERNAL_CACHE_TTL_SECONDS
        self.table.put_item(Item={
            "PK": f"TENANT#{tenant_id}",
            "SK": f"EXTCACHE#{cache_key}",
            "tenant_id": tenant_id,
            "provider": provider,
            "results": results_json,
            "content_hmac": content_hmac,
            "hmac_key_version": hmac_key_version,
            "cached_at": now.isoformat(),
            "ttl": ttl,
        })

    def get_tenant_monthly_budget(self, tenant_id, month_tag):
        """Read the monthly count for EXTBUDGET#{YYYY-MM}. Returns 0
        on miss or read error. Fail-open on read errors — the router
        falls through to the atomic increment which will fail closed
        on write if DynamoDB is unreachable."""
        try:
            response = self.table.get_item(Key={
                "PK": f"TENANT#{tenant_id}",
                "SK": f"EXTBUDGET#{month_tag}",
            })
            item = response.get("Item")
            if item is None:
                return 0
            raw = item.get("month_count", 0)
            try:
                return int(raw)
            except (TypeError, ValueError):
                return 0
        except Exception as e:
            logger.warning(
                "Monthly budget read failed for tenant=%s tag=%s: %s",
                tenant_id, month_tag, e,
            )
            return 0

    def increment_tenant_monthly_budget_atomic(
        self, tenant_id, month_tag, limit,
    ):
        """Atomically ADD 1 to EXTBUDGET#{tag} with a ConditionExpression
        refusing the increment when the cap is hit. Returns the post-
        increment count. Caller (router) catches the
        ConditionalCheckFailedException and returns a budget-exhausted
        structured tool response."""
        response = self.table.update_item(
            Key={
                "PK": f"TENANT#{tenant_id}",
                "SK": f"EXTBUDGET#{month_tag}",
            },
            UpdateExpression="ADD month_count :one",
            ConditionExpression=(
                "attribute_not_exists(month_count) OR month_count < :limit"
            ),
            ExpressionAttributeValues={":one": 1, ":limit": limit},
            ReturnValues="UPDATED_NEW",
        )
        new_val = response.get("Attributes", {}).get("month_count", 0)
        try:
            return int(new_val)
        except (TypeError, ValueError):
            return 0

    def get_session_external_count(self, tenant_id, session_id):
        """Read external_count attribute on a session item. Returns 0
        when the session or the attribute is missing."""
        try:
            response = self.table.get_item(
                Key={
                    "PK": f"TENANT#{tenant_id}",
                    "SK": f"SESSION#{session_id}",
                },
                ProjectionExpression="external_count",
            )
            item = response.get("Item")
            if item is None:
                return 0
            raw = item.get("external_count", 0)
            try:
                return int(raw)
            except (TypeError, ValueError):
                return 0
        except Exception as e:
            logger.warning(
                "Session external_count read failed for tenant=%s "
                "session=%s: %s",
                tenant_id, session_id, e,
            )
            return 0

    def increment_session_external_count_atomic(
        self, tenant_id, session_id, limit,
    ):
        """Atomically ADD 1 to external_count on the session item with
        a ConditionExpression refusing the write at the cap. Returns
        the post-increment count. Caller handles
        ConditionalCheckFailedException."""
        response = self.table.update_item(
            Key={
                "PK": f"TENANT#{tenant_id}",
                "SK": f"SESSION#{session_id}",
            },
            UpdateExpression="ADD external_count :one",
            ConditionExpression=(
                "attribute_not_exists(external_count) "
                "OR external_count < :limit"
            ),
            ExpressionAttributeValues={":one": 1, ":limit": limit},
            ReturnValues="UPDATED_NEW",
        )
        new_val = response.get("Attributes", {}).get("external_count", 0)
        try:
            return int(new_val)
        except (TypeError, ValueError):
            return 0


# ============================================================
# Module-level lazy singleton
#
# Lambda containers are reused across invocations. Creating a new
# DynamoStore (and its underlying boto3 resource + Table handle)
# on every invocation wastes ~50-100ms of cold-start time per call.
# A module-level singleton is the correct pattern: one boto3 resource
# per container lifetime.
#
# Tests can override the singleton via _reset_dynamo_store_singleton()
# or by passing dynamodb_resource directly to DynamoStore() for
# moto-backed tests.
# ============================================================

_dynamo_store_singleton: DynamoStore | None = None


def get_dynamo_store(table_name: str | None = None) -> DynamoStore:
    # NOT thread-safe — must not be called from within router.py ThreadPoolExecutor
    """Return the module-level DynamoStore singleton.

    On first call, instantiates with ``table_name`` (which MUST be
    provided). Subsequent calls return the cached instance — the
    ``table_name`` argument is ignored after the first call because
    the table name does not change within a Lambda container's
    lifetime.

    For tests that need a fresh instance or a different table name,
    call ``_reset_dynamo_store_singleton()`` first.
    """
    global _dynamo_store_singleton
    if _dynamo_store_singleton is not None:
        # F07 fix: catch mismatched table_name on subsequent calls
        # instead of silently ignoring it. This detects configuration
        # bugs where two callers disagree on the table name.
        # NP01: raise ValueError instead of assert (assert is stripped
        # by python -O).
        if table_name is not None:
            if _dynamo_store_singleton.table.name != table_name:
                raise ValueError(
                    f"DynamoStore singleton table mismatch: "
                    f"existing={_dynamo_store_singleton.table.name}, "
                    f"requested={table_name}"
                )
        return _dynamo_store_singleton
    if table_name is None:
        from ..config import DYNAMODB_TABLE
        table_name = DYNAMODB_TABLE
    _dynamo_store_singleton = DynamoStore(table_name)
    return _dynamo_store_singleton


def _reset_dynamo_store_singleton() -> None:
    """Reset the singleton — for test teardown only."""
    global _dynamo_store_singleton
    _dynamo_store_singleton = None
