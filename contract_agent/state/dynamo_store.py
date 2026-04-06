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
