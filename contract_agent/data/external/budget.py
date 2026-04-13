"""
Budget enforcement for external case-law search.

Two independent counters:

1. Per-session counter.
   Lives on the existing session DynamoDB item so it resets naturally
   with the session's 24-hour TTL (DynamoStore.SESSION_TTL_HOURS).
   Atomically incremented via UpdateItem ADD. Capped by
   config.MAX_EXTERNAL_SEARCHES. DEC-051 makes this cap independent
   from MAX_SEARCHES so the worst-case turn is 4 internal + 3 external.

2. Per-tenant monthly counter.
   Lives at PK=TENANT#{id}, SK=EXTBUDGET#{YYYY-MM}. Atomically
   incremented via UpdateItem ADD with a ConditionExpression that
   refuses the increment when the month count is already at the
   cap. On ConditionalCheckFailedException the router short-circuits
   with a "budget exhausted" structured response. The monthly
   partition key resets automatically at the month boundary without
   a cron job — the new month starts at 1.

Why not a shared counter: per-session catches the "one engineer
burns 200 calls" case. Per-tenant catches the "bill spike from a
misconfigured integration." Both failure modes need separate caps.

Why atomic DynamoDB operations and not read-modify-write: race
conditions under Lambda concurrency. Two concurrent invocations on
a warm pool would read the same counter value, both increment
locally, both write the same incremented value — losing one of
the increments. ADD + ConditionExpression is the idiomatic DDB
pattern for "count up but don't exceed N".
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

logger = logging.getLogger(__name__)


class BudgetExhaustedError(Exception):
    """Raised when a budget atomic increment is refused by DDB.

    The router catches this and turns it into a structured
    ``{"status": "budget_exhausted", ...}`` tool response. The agent
    then sees the tool result and MUST surface the exhaustion to the
    user per the system prompt contract in DEC-050.
    """

    def __init__(self, scope: str, limit: int):
        super().__init__(f"{scope} budget exhausted (limit={limit})")
        self.scope = scope
        self.limit = limit


class ExternalBudgetStore:
    """
    DynamoDB adapter for external-search budget counters.

    Accepts an injected dynamodb_resource for moto-based tests.
    """

    def __init__(self, table_name: str, dynamodb_resource=None):
        if dynamodb_resource is None:
            import boto3
            dynamodb_resource = boto3.resource(
                "dynamodb", region_name="eu-central-1"
            )
        self.table = dynamodb_resource.Table(table_name)

    # ------------------------------------------------------------
    # Per-session counter (MAX_EXTERNAL_SEARCHES)
    # ------------------------------------------------------------

    def get_session_external_count(
        self, tenant_id: str, session_id: str
    ) -> int:
        """
        Read the current per-session external_count attribute.
        Returns 0 if the session or the attribute is missing.
        """
        try:
            response = self.table.get_item(
                Key={
                    "PK": f"TENANT#{tenant_id}",
                    "SK": f"SESSION#{session_id}",
                },
                ProjectionExpression="external_count",
            )
        except Exception as e:
            logger.warning(
                "Budget session read failed for tenant=%s session=%s: %s",
                tenant_id, session_id, e,
            )
            return 0

        item = response.get("Item")
        if item is None:
            return 0
        raw = item.get("external_count", 0)
        try:
            return int(raw)
        except (TypeError, ValueError):
            return 0

    def increment_session_external_count_atomic(
        self,
        tenant_id: str,
        session_id: str,
        limit: int,
    ) -> int:
        """
        Atomically ADD 1 to external_count on the session item, with a
        ConditionExpression refusing the write when the pre-increment
        value is already >= limit.

        Returns the POST-increment count on success.
        Raises BudgetExhaustedError when the cap is already hit.

        NOTE: This uses ``UpdateItem(..., ReturnValues="UPDATED_NEW")``
        so we get the post-increment value back in a single round-trip.
        The condition ``external_count < :limit OR
        attribute_not_exists(external_count)`` handles the first-ever
        call (no attribute on the item yet) as equivalent to a count of 0.
        """
        try:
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
                ExpressionAttributeValues={
                    ":one": 1,
                    ":limit": limit,
                },
                ReturnValues="UPDATED_NEW",
            )
        except Exception as e:
            # Distinguish between ConditionalCheckFailedException (budget
            # hit) and transient DDB errors. boto3 exposes the former as
            # .response["Error"]["Code"] == "ConditionalCheckFailedException".
            code = ""
            resp = getattr(e, "response", None)
            if isinstance(resp, dict):
                code = resp.get("Error", {}).get("Code", "")
            if code == "ConditionalCheckFailedException":
                raise BudgetExhaustedError("session", limit) from e
            logger.warning(
                "Budget session increment failed for tenant=%s "
                "session=%s: %s",
                tenant_id, session_id, e,
            )
            raise

        new_val = response.get("Attributes", {}).get("external_count", 0)
        try:
            return int(new_val)
        except (TypeError, ValueError):
            return 0

    # ------------------------------------------------------------
    # Per-tenant monthly counter (EXTERNAL_PROVIDER_MONTHLY_BUDGET)
    # ------------------------------------------------------------

    @staticmethod
    def _month_tag(now: datetime | None = None) -> str:
        """Return the YYYY-MM tag for partitioning the monthly counter.

        Always UTC — tenants in different timezones share the same
        billing window. A cron job is NOT required to reset at the
        month boundary; the new partition key simply does not exist
        yet and the first write starts at 1 via the same ADD pattern.
        """
        n = now or datetime.now(timezone.utc)
        return n.strftime("%Y-%m")

    def get_tenant_monthly_budget(
        self, tenant_id: str, month_tag: str | None = None
    ) -> int:
        """Read the current monthly count. Returns 0 on miss."""
        tag = month_tag or self._month_tag()
        try:
            response = self.table.get_item(
                Key={
                    "PK": f"TENANT#{tenant_id}",
                    "SK": f"EXTBUDGET#{tag}",
                },
                ProjectionExpression="month_count",
            )
        except Exception as e:
            logger.warning(
                "Budget monthly read failed for tenant=%s tag=%s: %s",
                tenant_id, tag, e,
            )
            return 0
        item = response.get("Item")
        if item is None:
            return 0
        raw = item.get("month_count", 0)
        try:
            return int(raw)
        except (TypeError, ValueError):
            return 0

    def increment_tenant_monthly_budget_atomic(
        self,
        tenant_id: str,
        limit: int,
        month_tag: str | None = None,
    ) -> int:
        """
        Atomically ADD 1 to the monthly EXTBUDGET# counter with a
        ConditionExpression refusing the write when the cap is hit.
        Returns the post-increment value. Raises BudgetExhaustedError
        on ConditionalCheckFailedException.
        """
        tag = month_tag or self._month_tag()
        try:
            response = self.table.update_item(
                Key={
                    "PK": f"TENANT#{tenant_id}",
                    "SK": f"EXTBUDGET#{tag}",
                },
                UpdateExpression="ADD month_count :one",
                ConditionExpression=(
                    "attribute_not_exists(month_count) "
                    "OR month_count < :limit"
                ),
                ExpressionAttributeValues={
                    ":one": 1,
                    ":limit": limit,
                },
                ReturnValues="UPDATED_NEW",
            )
        except Exception as e:
            code = ""
            resp = getattr(e, "response", None)
            if isinstance(resp, dict):
                code = resp.get("Error", {}).get("Code", "")
            if code == "ConditionalCheckFailedException":
                raise BudgetExhaustedError("tenant_monthly", limit) from e
            logger.warning(
                "Budget monthly increment failed for tenant=%s tag=%s: %s",
                tenant_id, tag, e,
            )
            raise

        new_val = response.get("Attributes", {}).get("month_count", 0)
        try:
            return int(new_val)
        except (TypeError, ValueError):
            return 0
