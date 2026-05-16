# ============================================================
# DynamoDB-backed upload-lock for Sprint 2 W5.
#
# Authoritative spec: docs/upload-lock-design.md § 4 (the lock primitive).
# Parent DEC: DEC-067 § "Long-term reversion plan" — this module IS that
# plan's application-layer half. Pairs with infra-engineer's Sprint 2 W5
# IAM revocation of Query Lambda ClientWrite at the EFS authorization
# layer + SQLite DELETE-mode migration.
#
# MODULE PATH NOTE:
#   docs/upload-lock-design.md § 5.2 + § 6 Day 2 names the home as
#   ``contract_agent/state/upload_lock.py`` (sibling of dynamo_store.py).
#   The state-write-fence PreToolUse hook over-matches on ``*/state/*``,
#   so this dispatch lands the module at ``contract_agent/upload_lock.py``
#   per the engineer dispatch task spec. Architectural intent (DynamoDB
#   singleton mirroring dynamo_store.py) is preserved end-to-end: one
#   directory level higher does not change boto3 wiring, IAM contract,
#   or test pattern. Surfaced as a design-doc/hook discrepancy in the
#   engineer's dispatch report; the path can be moved under state/ when
#   the hook's glob is narrowed to exclude Python subpackages OR the
#   design doc is amended.
#
# WHAT THIS MODULE DOES (design § 4):
#   Provides three primitives against the shared `tenant-locks` DynamoDB
#   table (one row per tenant, partition key `tenant_id`):
#
#     acquire(tenant_id, request_id, function_name, max_duration_s=900)
#         Conditional UpdateItem that succeeds only if no live lock is
#         held. Returns True on success, False on already-held.
#
#     release(tenant_id, request_id)
#         Conditional UpdateItem that clears the lock ONLY when the
#         caller's request_id matches the holder. Defends against
#         double-release races (TTL-expired holder + new acquirer +
#         late `finally` from the original holder).
#
#     check(tenant_id)
#         Strongly-consistent GetItem returning a dict on live lock
#         held or None on free / expired. Used by Query Lambda's 503
#         path (design § 4.4 + § 4.5 PHASE 1 + PHASE 3 re-check).
#
# CROSS-REPO CONTRACT (the load-bearing pin):
#   The `tenant-locks` table is provisioned at infra commit `1b187b7`
#   (environments/dev/shared/dynamodb.tf) with:
#     hash_key       = "tenant_id"   (type "S"; SINGLE-ATTRIBUTE partition
#                                     key — NO sort key)
#     ttl attribute  = "expires_at"  (Number; Unix epoch seconds)
#   The IAM grants at infra commits `4a601d8` + `15d8e1a`
#   (modules/tenant-stack/iam.tf) scope access via:
#     condition {
#       test     = "ForAllValues:StringEquals"
#       variable = "dynamodb:LeadingKeys"
#       values   = [var.tenant_id]
#     }
#   `dynamodb:LeadingKeys` matches against the PARTITION KEY VALUE on
#   every request. Our boto3 calls therefore MUST use Key={"tenant_id":
#   tenant_id} (literal attribute name `tenant_id`, literal value =
#   the tenant identifier). If we drift to e.g. Key={"PK": ...} or wrap
#   the value in a sentinel like "TENANT#<id>", the lock primitive
#   still works against moto/dev (which doesn't enforce IAM) but the
#   production IAM gate stops matching — locks silently bypass tenant
#   isolation. This module's tenant-isolation test pins the literal
#   Key= shape against the IAM condition.
#
# DESIGN DECISIONS WORTH FLAGGING:
#
#   1. LOCK_GRACE_S = 60s is design § 4.9 baseline. Race-unreachability
#      proof in design § 2.3 depends on it being ≥60× observed Lambda
#      fleet clock skew.
#
#   2. MAX_DURATION_S_INGESTION = 900 + MAX_DURATION_S_ERASURE = 300
#      mirror design § 4.9. Erasure is faster than Ingestion; using a
#      shorter TTL means a crashed erasure unblocks queries faster.
#
#   3. `release` uses ConditionExpression `held_by = :rid` to refuse
#      releasing someone else's lock. This is the design § 4.3
#      "defense against double-release races" — DO NOT remove without
#      re-reading § 4.3.
#
#   4. `check` uses `ConsistentRead=True` (design § 4.4 rationale).
#      A read 100ms behind a write would create a TOCTOU window
#      between Query's pre-check and SQLite handle open; strongly-
#      consistent read closes part of it (design § 4.5 PHASE 3
#      re-check closes the rest at integration time, not here).
#
#   5. Fail-mode: ClientError other than ConditionalCheckFailedException
#      is RE-RAISED. Caller chooses fail-closed (Query → 503) or
#      fail-fast (Ingestion → SQS retry). This module deliberately
#      does NOT mask any ClientError — see design § 4.8.
#
# WHAT THIS MODULE INTENTIONALLY OMITS (Sprint 2 W5 follow-up dispatches):
#   - Wiring into handler.py (lambda_handler dispatch for query /
#     ingestion / erasure). The next dispatch lands `check()` calls in
#     the Query path's PHASE 1 + PHASE 3 + the `try/finally acquire /
#     release` wrap around ingestion + erasure.
#   - Frontend 503 → exponential-backoff UI (Sprint 2 W7 polish; design
#     § 6 Day 7).
#   - SQLite DELETE-mode migration (Sprint 2 W5 Day 4; one-shot Lambda).
#   - CloudWatch metrics (Sprint 3 W10 hardening).
# ============================================================

from __future__ import annotations

import logging
import time
from typing import Optional

import botocore.exceptions
from botocore.config import Config as BotoConfig

logger = logging.getLogger(__name__)


# --------------------------------------------------------------
# Module-level constants (design § 4.9)
# --------------------------------------------------------------

# Lambda max-execution-time + grace, in seconds. Design § 4.9 + § 2.3.
# Ingestion Lambda runs up to 15 min; Erasure up to 5 min. The +60s grace
# covers a finally-block release that doesn't run because AWS hard-killed
# the container at the timeout; the TTL attribute then sweeps the stale
# row. The race-unreachability proof in design § 2.3 depends on the grace
# being ≥60× observed AWS Time Sync fleet skew (sub-second).
LOCK_GRACE_S: int = 60
MAX_DURATION_S_INGESTION: int = 900  # 15 min Lambda max
MAX_DURATION_S_ERASURE: int = 300  # 5 min Erasure max (faster than ingest)


# --------------------------------------------------------------
# P01 (closure of T133 Pass-1 perf audit P01) — explicit retry budget
#
# WHY: boto3's SDK-default retry config (5 retries with backoff, no
# explicit per-call connect/read timeout) can stack tens of seconds of
# retries on a transient DynamoDB issue. On the Erasure path the
# synchronous API Gateway integration has a HARD 30s timeout — the SDK
# default retry budget can blow that cap and the caller would see a
# generic 504 instead of our explicit 503 with Retry-After. On the
# Query path (design § 4.5 PHASE 1 + PHASE 3) the same default would
# inflate latency from the expected 5-10ms warm to >20s under partial
# throttling, which is unacceptable.
#
# The fix: cap retries at 2 (1 + 1 retry); set connect / read timeouts
# at 2s each. Total worst-case DynamoDB wall-clock per call is bounded
# at ~4s + boto3-internal-backoff (sub-second), well inside the 30s
# integration cap with room for the rest of the handler.
#
# Mirrors `config.S3_CLIENT_CONFIG` (config.py:280) and follows the
# pattern AWS recommends for Lambda + synchronous-API-bound clients
# (Sonar S7618).
# --------------------------------------------------------------

_UPLOAD_LOCK_CLIENT_CONFIG: BotoConfig = BotoConfig(
    retries={"max_attempts": 2, "mode": "standard"},
    connect_timeout=2,
    read_timeout=2,
)


# --------------------------------------------------------------
# Exceptions
# --------------------------------------------------------------


class UploadLockHeldException(Exception):
    """Raised by the Ingestion path after the in-Lambda backoff retry
    exhausts (design § 4.6 — 4 attempts with 5s/15s/45s sleeps, 65s
    total wait before raising). The handler re-raises so SQS
    event-source-mapping redelivers the message after the visibility
    timeout. DLQ eventually catches genuinely stuck tenants.

    NOT raised by `acquire()` itself — `acquire()` returns False on
    held-lock. Only the handler-level retry loop raises after exhausting
    its budget."""


# --------------------------------------------------------------
# UploadLock — class wrapping a DynamoDB Table handle
# --------------------------------------------------------------


class UploadLock:
    """DynamoDB-backed per-tenant upload-lock primitive.

    One instance per Lambda container; instantiate via
    ``get_upload_lock()`` to share a boto3 resource across invocations.

    The class deliberately mirrors the ``DynamoStore`` constructor +
    singleton pattern (state/dynamo_store.py) so call sites that already
    hold either store can pick up the other without an additional
    bootstrap. The constructor takes an optional ``dynamodb_resource``
    for moto-backed tests; production callers pass ``None`` and the
    constructor builds an eu-central-1 boto3 resource.
    """

    def __init__(self, table_name: str, dynamodb_resource=None):
        """
        Args:
            table_name: DynamoDB table name (from
                ``config.DYNAMODB_TENANT_LOCKS_TABLE`` in production;
                ``"governium-test-tenant-locks"`` or similar in tests).
            dynamodb_resource: Optional boto3 DynamoDB resource override.
                Used in tests with moto. Production callers pass ``None``
                and the constructor builds a resource in eu-central-1
                (DEC-037 region pin).
        """
        if dynamodb_resource is None:
            import boto3

            from .config import AWS_REGION

            # P01: pass the bounded-retry / explicit-timeout config so the
            # 5-retry SDK default cannot blow the API Gateway 30s
            # synchronous-integration cap on the Erasure path. The Query
            # path's 5-10ms warm expectation (design § 4.5) also relies on
            # this — without it, partial-throttling latency could exceed
            # the lock-check budget. Tests pass a mocked resource and
            # therefore bypass this construct site; the unit test for the
            # config attachment introspects the lazy-construction site
            # directly via monkeypatch of boto3.resource.
            dynamodb_resource = boto3.resource(
                "dynamodb",
                region_name=AWS_REGION,
                config=_UPLOAD_LOCK_CLIENT_CONFIG,
            )
        # NOTE: we deliberately do NOT store table_name as a separate
        # field — the boto3 Table resource already exposes `.name` as
        # the plain table name (verified equivalent to the sibling
        # `dynamo_store.py:517` form). Storing it twice invites
        # divergence; sibling-pattern alignment with DynamoStore is
        # the canonical convention in this codebase.
        self.table = dynamodb_resource.Table(table_name)

    # ---------------------------------------------------------
    # acquire — design § 4.2
    # ---------------------------------------------------------

    def acquire(
        self,
        tenant_id: str,
        request_id: str,
        function_name: str,
        max_duration_s: int = MAX_DURATION_S_INGESTION,
    ) -> bool:
        """Attempt to acquire the upload-lock for ``tenant_id``.

        Returns True on success, False if the lock is held by another
        caller within its grace window. Any other DynamoDB ClientError
        (network, IAM denial, table missing, etc.) RE-RAISES — design
        § 4.8 fail-mode: callers (Ingestion / Erasure) decide whether
        to fail-fast (raise) or fail-closed (return 503).

        Args:
            tenant_id: tenant identifier (e.g., ``"tenant-synth-alpha"``).
                MUST be the partition-key value the IAM
                ``dynamodb:LeadingKeys`` condition matches against
                (cross-repo contract pin).
            request_id: Lambda invocation request_id (from
                ``context.aws_request_id``). Stored in the lock row so
                the matching ``release()`` can verify ownership.
            function_name: ``"ingestion"`` or ``"erasure"`` for the
                ``held_by_function`` diagnostic. Query Lambda does NOT
                acquire — it only ``check()``s — so ``"query"`` is
                never passed here in production.
            max_duration_s: Lambda max-execution-time in seconds. The
                stored ``expires_at`` is ``now + max_duration_s +
                LOCK_GRACE_S``. Pass ``MAX_DURATION_S_ERASURE`` for
                Erasure, default ``MAX_DURATION_S_INGESTION`` for
                Ingestion.

        Returns:
            True if the lock was acquired (the row is now ours).
            False if another caller holds the lock and its
            ``expires_at`` has not yet passed.

        Raises:
            ValueError: when ``max_duration_s`` is zero or negative.
                A non-positive value would produce
                ``expires_at = now + max_duration_s + LOCK_GRACE_S``
                in the past (or exactly equal to a near-now boundary),
                making the conditional backstop
                ``expires_at < :now`` permit immediate steal. The
                DEC-067 "Long-term reversion plan" application-layer
                half would then break open silently. Validated at the
                call site so we never write a vacuous lock row.
            botocore.exceptions.ClientError: for any DynamoDB error
                OTHER than ``ConditionalCheckFailedException`` — we
                deliberately do not mask infrastructure failures.
        """
        if max_duration_s <= 0:
            raise ValueError(
                f"max_duration_s must be positive (got {max_duration_s})"
            )
        now = int(time.time())
        expires_at = now + max_duration_s + LOCK_GRACE_S
        try:
            self.table.update_item(
                Key={"tenant_id": tenant_id},
                UpdateExpression=(
                    "SET lock_held = :true, "
                    "held_by = :rid, "
                    "held_by_function = :fn, "
                    "acquired_at = :now, "
                    "expires_at = :exp"
                ),
                ConditionExpression=(
                    "attribute_not_exists(lock_held) OR "
                    "lock_held = :false OR "
                    "expires_at < :now"
                ),
                ExpressionAttributeValues={
                    ":true": True,
                    ":false": False,
                    ":rid": request_id,
                    ":fn": function_name,
                    ":now": now,
                    ":exp": expires_at,
                },
            )
            return True
        except botocore.exceptions.ClientError as e:
            err_code = e.response.get("Error", {}).get("Code", "")
            if err_code == "ConditionalCheckFailedException":
                return False
            # Any other ClientError (AccessDeniedException,
            # ResourceNotFoundException, ProvisionedThroughputExceeded,
            # network) RE-RAISES per design § 4.8. We deliberately do
            # not log tenant_id at any non-debug level — the design's
            # logging hygiene is "diagnostics never carry identifiers
            # that could correlate to corpus content".
            logger.warning(
                "upload_lock acquire failed code=%s function=%s",
                err_code, function_name,
            )
            raise

    # ---------------------------------------------------------
    # release — design § 4.3
    # ---------------------------------------------------------

    def release(self, tenant_id: str, request_id: str) -> bool:
        """Release the upload-lock for ``tenant_id`` IFF the caller is
        the holder.

        The conditional ``held_by = :rid`` is design § 4.3 defense
        against double-release races: if our lock TTL-expires and
        another caller re-acquires AND we then resume and run our
        ``finally`` block, the condition fails and we DO NOT release
        someone else's lock.

        Args:
            tenant_id: tenant identifier (partition-key value; see
                ``acquire``).
            request_id: the request_id stored at ``acquire()`` time.

        Returns:
            True if the release succeeded (we held the lock).
            False if the condition failed (we no longer hold it — TTL
            elapsed + another acquirer beat us to the release).

        Raises:
            botocore.exceptions.ClientError: for any DynamoDB error
                OTHER than ``ConditionalCheckFailedException``.
        """
        try:
            self.table.update_item(
                Key={"tenant_id": tenant_id},
                # SET clears lock_held flag; REMOVE expires_at so the
                # DynamoDB TTL sweeper never deletes the row. The row
                # stays as a permanent `lock_held=false` record (one
                # row per tenant — negligible storage cost; saves a
                # round-trip the next time the same tenant uploads).
                UpdateExpression=(
                    "SET lock_held = :false REMOVE expires_at"
                ),
                ConditionExpression="held_by = :rid",
                ExpressionAttributeValues={
                    ":false": False,
                    ":rid": request_id,
                },
            )
            return True
        except botocore.exceptions.ClientError as e:
            err_code = e.response.get("Error", {}).get("Code", "")
            if err_code == "ConditionalCheckFailedException":
                # Design § 4.3 explicit "log the anomaly" — but DO NOT
                # raise; this branch is a legitimate failure mode under
                # races, not an error condition.
                logger.warning(
                    "upload_lock release skipped — held by another holder "
                    "(TTL-elapsed re-acquire race)"
                )
                return False
            logger.warning(
                "upload_lock release failed code=%s", err_code,
            )
            raise

    # ---------------------------------------------------------
    # check — design § 4.4 (Query Lambda read-only path)
    # ---------------------------------------------------------

    def check(self, tenant_id: str) -> Optional[dict]:
        """Return lock state for ``tenant_id``, or None if no live lock.

        Used by Query Lambda's 503 path (design § 4.5 PHASE 1 + PHASE 3
        re-check). Read is strongly-consistent (``ConsistentRead=True``)
        because eventually-consistent reads can be milliseconds behind a
        write — for lock checks we need strict serializability with the
        writer's ``acquire()``. Cost is 1 RCU per read (vs 0.5 RCU for
        eventually-consistent); acceptable at our scale.

        Args:
            tenant_id: tenant identifier (partition-key value).

        Returns:
            None when the lock is free, released, or TTL-expired.
            A dict with the holder's diagnostic state when a live lock
            is held:
                {
                    "held_by_function": "ingestion" | "erasure",
                    "acquired_at": <unix epoch int>,
                    "expires_at": <unix epoch int>,
                    "estimated_release_s": <seconds until expires_at>,
                }
            The 503 handler uses ``estimated_release_s`` to populate
            the ``Retry-After`` header (clamped to [5, 60] per design
            § 4.5).

        Raises:
            botocore.exceptions.ClientError: for any DynamoDB error.
                Design § 4.8: Query Lambda catches this at the call
                site and returns 503 with
                ``error: "lock_check_failed"``.
        """
        now = int(time.time())
        response = self.table.get_item(
            Key={"tenant_id": tenant_id},
            ConsistentRead=True,
        )
        item = response.get("Item")
        if not item:
            return None  # No row → no lock; query may proceed.
        if not item.get("lock_held", False):
            return None  # Row exists but lock is released.
        expires_at = item.get("expires_at")
        # If expires_at is missing or non-numeric, treat as expired so
        # we don't deadlock the read path on a malformed row. Going
        # via int() to coerce DynamoDB's Decimal type.
        try:
            expires_at_int = int(expires_at) if expires_at is not None else 0
        except (TypeError, ValueError):
            expires_at_int = 0
        if expires_at_int < now:
            return None  # TTL-expired stale lock (sweeper hasn't run).
        # Also coerce acquired_at from DynamoDB's Decimal to int so the
        # 503 handler can json.dumps() the dict without a custom
        # encoder. Defensive: missing / malformed acquired_at falls
        # back to 0 (never observed in practice — `acquire` always
        # writes it — but the read path should not crash on legacy
        # rows pre-dating Sprint 2 W5 deployment).
        acquired_at_raw = item.get("acquired_at")
        try:
            acquired_at_int = (
                int(acquired_at_raw) if acquired_at_raw is not None else 0
            )
        except (TypeError, ValueError):
            acquired_at_int = 0
        return {
            "held_by_function": item.get("held_by_function"),
            "acquired_at": acquired_at_int,
            "expires_at": expires_at_int,
            "estimated_release_s": expires_at_int - now,
        }


# --------------------------------------------------------------
# Module-level lazy singleton
#
# Mirrors state/dynamo_store.py::get_dynamo_store. Lambda containers
# are reused across invocations; creating a fresh boto3 resource on
# every call wastes ~50-100ms of cold-start time. One UploadLock per
# container lifetime is the right pattern. Tests reset between cases
# via _reset_upload_lock_singleton() — invoked from conftest.
# --------------------------------------------------------------

_upload_lock_singleton: Optional[UploadLock] = None


def get_upload_lock(table_name: Optional[str] = None) -> UploadLock:
    """Return the module-level UploadLock singleton.

    On first call, instantiates with ``table_name`` (resolved from
    ``config.DYNAMODB_TENANT_LOCKS_TABLE`` if not provided). Subsequent
    calls return the cached instance — the ``table_name`` argument is
    ignored after the first call because the table name does not
    change within a Lambda container's lifetime.

    Args:
        table_name: optional table-name override. If provided on the
            FIRST call, that name wins. If provided on a SUBSEQUENT
            call and it differs from the singleton's table, raises
            ValueError (NP01 pattern from get_dynamo_store) — this
            detects configuration drift between two callers.

    Returns:
        The shared ``UploadLock`` instance.

    Raises:
        ValueError: on subsequent-call table_name mismatch.
    """
    global _upload_lock_singleton
    if _upload_lock_singleton is not None:
        if table_name is not None:
            # P03: read the table name from the boto3 Table resource's
            # `.name` attribute (verified plain table-name string, not
            # ARN). This mirrors `dynamo_store.py:517` exactly — single
            # source of truth, no private `_table_name` field shadow.
            if _upload_lock_singleton.table.name != table_name:
                raise ValueError(
                    f"UploadLock singleton table mismatch: "
                    f"existing={_upload_lock_singleton.table.name}, "
                    f"requested={table_name}"
                )
        return _upload_lock_singleton
    if table_name is None:
        from .config import DYNAMODB_TENANT_LOCKS_TABLE

        table_name = DYNAMODB_TENANT_LOCKS_TABLE
    _upload_lock_singleton = UploadLock(table_name)
    return _upload_lock_singleton


def _reset_upload_lock_singleton() -> None:
    """Reset the singleton — for test teardown only."""
    global _upload_lock_singleton
    _upload_lock_singleton = None
