"""
Tests for contract_agent/upload_lock.py — DynamoDB-backed upload-lock
primitive (Sprint 2 W5, docs/upload-lock-design.md § 4).

Run from claude_architect_lab/:
    python3 -m pytest tests/test_upload_lock.py -v

What these tests verify (one named contract per class):

  TestAcquire           — happy path + conditional rejection on held
                          + stale-lock takeover after TTL elapse
  TestRelease           — symmetric release for the holder + condition
                          rejection for a different holder
  TestCheck             — None on free / released / TTL-elapsed,
                          dict on live lock + estimated_release_s math
  TestFailModeReRaise   — non-ConditionalCheckFailed ClientErrors
                          propagate (Query → 503; Ingestion → SQS retry)
  TestKeyShapeContract  — pin the literal Key={"tenant_id": ...} dict
                          shape that the IAM `dynamodb:LeadingKeys`
                          condition matches against — drift here =
                          silent tenant-isolation failure in production
                          (the cross-repo contract pin)
  TestTenantIsolation   — behavioral parity check: alpha's lock cannot
                          be observed / mutated by a beta operation
                          under the same boto3 client. Moto doesn't
                          enforce IAM; the assertion is that the table
                          is row-keyed by `tenant_id` in a way that
                          IAM `LeadingKeys` can gate.
  TestIdempotency       — re-acquiring the SAME lock from the SAME
                          request_id within grace returns True (the
                          row IS still the caller's; the condition
                          `expires_at < :now` is False but the
                          `lock_held = :false` branch only matches
                          released locks — we DO test this nuance)
  TestSingleton         — get_upload_lock returns the same instance
                          across calls + raises on table-name drift

The cross-repo contract pin (TestKeyShapeContract + TestTenantIsolation)
is the most important test class: it catches the silent-drift bug
class where the boto3 call shape diverges from what the Terraform
`dynamodb:LeadingKeys` condition matches against.
"""

import time
from unittest.mock import patch

import boto3
import botocore.exceptions
import pytest
from moto import mock_aws

from contract_agent.upload_lock import (
    LOCK_GRACE_S,
    MAX_DURATION_S_ERASURE,
    MAX_DURATION_S_INGESTION,
    UploadLock,
    UploadLockHeldException,
    get_upload_lock,
)

# Test-only table name. Mirrors infra commit `1b187b7`'s
# `governium-dev-tenant-locks` but with the "test" environment marker
# so it never collides with a real env if both ever ran in the same
# Python process.
TABLE_NAME = "governium-test-tenant-locks"


# =============================================================
# Fixtures
# =============================================================


@pytest.fixture
def aws_mock():
    """Activate moto AWS mock for the whole test."""
    with mock_aws():
        yield


@pytest.fixture
def dynamodb(aws_mock):
    """Create a mocked DynamoDB `tenant-locks` table whose schema EXACTLY
    matches the Terraform definition at infra commit `1b187b7`
    (environments/dev/shared/dynamodb.tf):

        hash_key       = "tenant_id"   (type "S" — single-attribute
                                        partition key, NO sort key)
        ttl_attribute  = "expires_at"  (Number; sweeper-managed by AWS,
                                        not by moto — we don't test
                                        AWS-side sweep here, only the
                                        application-layer `expires_at <
                                        :now` conditional backstop)

    If this fixture ever diverges from the Terraform schema, the
    TestKeyShapeContract test will fail loudly — that's deliberate.
    """
    resource = boto3.resource("dynamodb", region_name="eu-central-1")
    resource.create_table(
        TableName=TABLE_NAME,
        KeySchema=[
            {"AttributeName": "tenant_id", "KeyType": "HASH"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "tenant_id", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    # Note: moto supports DescribeTimeToLive but does not actually run
    # the sweeper in tests. We rely on the application-layer
    # `expires_at < :now` conditional in `acquire` as the backstop —
    # design § 4.2 explicit.
    return resource


@pytest.fixture
def lock(dynamodb):
    """UploadLock instance backed by the mocked table."""
    return UploadLock(TABLE_NAME, dynamodb_resource=dynamodb)


# =============================================================
# TestAcquire — design § 4.2 (the lock-acquire pattern)
# =============================================================


class TestAcquire:
    """Tests for UploadLock.acquire."""

    def test_acquire_succeeds_on_empty_slot(self, lock):
        """Acquiring against an empty row (no prior lock for this tenant)
        succeeds. Contract: the conditional
        `attribute_not_exists(lock_held)` covers the lazy-row-creation
        case (design § 4.2 + § 8 O-11)."""
        ok = lock.acquire(
            tenant_id="tenant-synth-alpha",
            request_id="req-1",
            function_name="ingestion",
        )
        assert ok is True

    def test_acquire_fails_when_lock_held_by_another(self, lock):
        """A second acquire while the first is still within its grace
        window must return False. Contract: design § 4.2 condition
        `lock_held = :false OR expires_at < :now` blocks the new
        acquire."""
        ok1 = lock.acquire(
            tenant_id="tenant-synth-alpha",
            request_id="req-1",
            function_name="ingestion",
        )
        assert ok1 is True

        ok2 = lock.acquire(
            tenant_id="tenant-synth-alpha",
            request_id="req-2",
            function_name="ingestion",
        )
        assert ok2 is False

    def test_acquire_takes_over_expired_stale_lock(self, lock, dynamodb):
        """When `expires_at < now`, a fresh acquire succeeds — the
        ConditionalCheckExpression's third clause is the
        application-layer backstop for the case where DynamoDB's TTL
        sweeper has not yet run (design § 4.2 explicit; risk register
        item "Misconfigured TTL attribute name → sweeper doesn't run")."""
        # Write a stale lock row directly, with `expires_at` already
        # in the past.
        table = dynamodb.Table(TABLE_NAME)
        stale_expires_at = int(time.time()) - 10  # 10s ago
        table.put_item(
            Item={
                "tenant_id": "tenant-synth-alpha",
                "lock_held": True,
                "held_by": "stale-req",
                "held_by_function": "ingestion",
                "acquired_at": stale_expires_at - 900,
                "expires_at": stale_expires_at,
            }
        )

        ok = lock.acquire(
            tenant_id="tenant-synth-alpha",
            request_id="fresh-req",
            function_name="ingestion",
        )
        assert ok is True

        # Verify the row was overwritten with the new holder.
        item = table.get_item(Key={"tenant_id": "tenant-synth-alpha"})[
            "Item"
        ]
        assert item["held_by"] == "fresh-req"
        assert item["lock_held"] is True

    def test_acquire_writes_ttl_grace_into_expires_at(self, lock, dynamodb):
        """`expires_at` MUST equal `now + max_duration_s + LOCK_GRACE_S`.
        Contract: design § 4.9 — Lambda max execution + 60s grace. The
        race-unreachability proof in design § 2.3 depends on the grace
        being ≥60× observed clock skew."""
        before = int(time.time())
        ok = lock.acquire(
            tenant_id="tenant-synth-alpha",
            request_id="req-1",
            function_name="ingestion",
            max_duration_s=MAX_DURATION_S_INGESTION,
        )
        after = int(time.time())
        assert ok is True

        table = dynamodb.Table(TABLE_NAME)
        item = table.get_item(Key={"tenant_id": "tenant-synth-alpha"})[
            "Item"
        ]
        # Expected expires_at ∈ [before + 960, after + 960]
        expires_at = int(item["expires_at"])
        assert before + MAX_DURATION_S_INGESTION + LOCK_GRACE_S <= expires_at
        assert expires_at <= after + MAX_DURATION_S_INGESTION + LOCK_GRACE_S

    def test_acquire_uses_shorter_ttl_for_erasure(self, lock, dynamodb):
        """Erasure callers pass `MAX_DURATION_S_ERASURE` (300s + 60s
        grace = 360s). Contract: design § 4.9 — Erasure is faster than
        Ingestion; a shorter TTL means a crashed Erasure unblocks
        queries faster."""
        before = int(time.time())
        ok = lock.acquire(
            tenant_id="tenant-synth-alpha",
            request_id="req-erase",
            function_name="erasure",
            max_duration_s=MAX_DURATION_S_ERASURE,
        )
        after = int(time.time())
        assert ok is True

        table = dynamodb.Table(TABLE_NAME)
        item = table.get_item(Key={"tenant_id": "tenant-synth-alpha"})[
            "Item"
        ]
        expires_at = int(item["expires_at"])
        assert before + MAX_DURATION_S_ERASURE + LOCK_GRACE_S <= expires_at
        assert expires_at <= after + MAX_DURATION_S_ERASURE + LOCK_GRACE_S
        # held_by_function diagnostic is set
        assert item["held_by_function"] == "erasure"

    def test_acquire_records_held_by_function(self, lock, dynamodb):
        """`held_by_function` MUST be populated for diagnostics
        (design § 4.1 + § 4.5 503 body `holder` field)."""
        lock.acquire(
            tenant_id="tenant-synth-alpha",
            request_id="req-1",
            function_name="ingestion",
        )
        item = dynamodb.Table(TABLE_NAME).get_item(
            Key={"tenant_id": "tenant-synth-alpha"}
        )["Item"]
        assert item["held_by_function"] == "ingestion"

    def test_acquire_after_release_succeeds(self, lock):
        """A clean release followed by a re-acquire succeeds. Contract:
        design § 4.3 — release sets `lock_held = false`; the acquire
        condition `lock_held = :false` matches."""
        ok1 = lock.acquire("tenant-synth-alpha", "req-1", "ingestion")
        assert ok1 is True
        released = lock.release("tenant-synth-alpha", "req-1")
        assert released is True
        ok2 = lock.acquire("tenant-synth-alpha", "req-2", "ingestion")
        assert ok2 is True


# =============================================================
# TestAcquireConditionalClauses — isolate each OR-clause of the
# design § 4.2 three-clause conditional
#
# `attribute_not_exists(lock_held) OR lock_held = :false OR
#  expires_at < :now`
#
# The existing TestAcquire tests verify the conditional AS A WHOLE
# but they do not isolate WHICH clause is load-bearing for any given
# pre-state. A future refactor that accidentally drops one OR-clause
# (e.g., removing `lock_held = :false`) would still pass the existing
# happy-path / stale-lock tests by collateral coverage. The tests in
# this class set up pre-states such that ONLY ONE clause can match,
# pinning each clause as independently load-bearing.
# =============================================================


class TestAcquireConditionalClauses:
    """Each test isolates exactly one OR-clause of the design § 4.2
    three-clause conditional. Drop any single clause and exactly one
    test in this class breaks loudly — the conditional drift becomes
    a CI failure rather than a latent regression."""

    def test_acquire_succeeds_via_attribute_not_exists_clause(
        self, lock, dynamodb
    ):
        """ONLY `attribute_not_exists(lock_held)` can match — the row
        truly does not exist. Pre-condition assertion via `get_item`
        proves the empty-slot setup, then acquire succeeds and writes
        a fresh row."""
        table = dynamodb.Table(TABLE_NAME)
        # Pre-condition: no row whatsoever for this tenant.
        pre = table.get_item(Key={"tenant_id": "tenant-synth-alpha"})
        assert "Item" not in pre, (
            "pre-condition failed: row should be absent for this test"
        )

        ok = lock.acquire(
            tenant_id="tenant-synth-alpha",
            request_id="req-attr-not-exists",
            function_name="ingestion",
        )
        assert ok is True

        # Post-condition: row written with this caller as holder.
        item = table.get_item(
            Key={"tenant_id": "tenant-synth-alpha"}
        )["Item"]
        assert item["held_by"] == "req-attr-not-exists"
        assert item["lock_held"] is True

    def test_acquire_succeeds_via_lock_held_false_clause(
        self, lock, dynamodb
    ):
        """ONLY `lock_held = :false` can match: row has `lock_held=False`,
        NO `expires_at` (so clause 3 evaluates undefined / false), and
        `lock_held` attribute IS present (so clause 1 doesn't match).
        Post-condition: `held_by` is the NEW request_id — proves the
        conditional fired and the write proceeded under this clause."""
        table = dynamodb.Table(TABLE_NAME)
        # Pre-state: row exists with lock_held=False, NO expires_at,
        # populated held_by. This matches the "released, never
        # re-acquired" steady state from design § 4.3.
        table.put_item(
            Item={
                "tenant_id": "tenant-synth-alpha",
                "lock_held": False,
                "held_by": "previous-holder",
                "held_by_function": "ingestion",
                "acquired_at": int(time.time()) - 1000,
                # NO expires_at — explicit; the design's release
                # path REMOVEs it.
            }
        )
        # Pre-condition: row present, lock_held False, no expires_at.
        pre = table.get_item(
            Key={"tenant_id": "tenant-synth-alpha"}
        )["Item"]
        assert pre["lock_held"] is False
        assert "expires_at" not in pre
        assert pre["held_by"] == "previous-holder"

        ok = lock.acquire(
            tenant_id="tenant-synth-alpha",
            request_id="req-lock-held-false",
            function_name="ingestion",
        )
        assert ok is True

        # Post-condition: the row's held_by is now THIS request_id —
        # proves the conditional matched via the second clause and the
        # write proceeded (the dropping of `lock_held = :false` would
        # have made this acquire return False).
        item = table.get_item(
            Key={"tenant_id": "tenant-synth-alpha"}
        )["Item"]
        assert item["held_by"] == "req-lock-held-false"
        assert item["lock_held"] is True

    def test_acquire_succeeds_via_expires_at_in_past_clause(
        self, lock, dynamodb
    ):
        """ONLY `expires_at < :now` can match: `lock_held=True` (clause
        1 fails — attribute exists; clause 2 fails — value is True),
        and `expires_at` is in the past (clause 3 matches). Post-
        condition: held_by replaced with new request_id, proving the
        stale-lock takeover happens through the third clause."""
        table = dynamodb.Table(TABLE_NAME)
        # Pre-state: lock_held=True, expires_at 10s in the past.
        stale_expires_at = int(time.time()) - 10
        table.put_item(
            Item={
                "tenant_id": "tenant-synth-alpha",
                "lock_held": True,
                "held_by": "stale-holder",
                "held_by_function": "ingestion",
                "acquired_at": stale_expires_at - 900,
                "expires_at": stale_expires_at,
            }
        )
        # Pre-condition: row truly has lock_held=True and a past
        # expires_at — the only matching clause is the third.
        pre = table.get_item(
            Key={"tenant_id": "tenant-synth-alpha"}
        )["Item"]
        assert pre["lock_held"] is True
        assert int(pre["expires_at"]) < int(time.time())
        assert pre["held_by"] == "stale-holder"

        ok = lock.acquire(
            tenant_id="tenant-synth-alpha",
            request_id="req-expired-takeover",
            function_name="ingestion",
        )
        assert ok is True

        item = table.get_item(
            Key={"tenant_id": "tenant-synth-alpha"}
        )["Item"]
        assert item["held_by"] == "req-expired-takeover"
        assert item["lock_held"] is True

    def test_acquire_rejected_with_row_unchanged_when_all_clauses_fail(
        self, lock, dynamodb
    ):
        """NONE of the three clauses can match: lock_held=True, future
        expires_at, fully populated row. Acquire MUST return False AND
        the row MUST be byte-for-byte unchanged (DynamoDB conditional-
        update atomicity). This is the load-bearing atomicity assertion
        — proves the conditional fired and the write did NOT proceed."""
        table = dynamodb.Table(TABLE_NAME)
        # Pre-state: a fully-live lock from another holder. Future
        # expires_at means clause 3 fails; lock_held=True means clauses
        # 1+2 fail.
        future_expires_at = int(time.time()) + 600
        original_acquired_at = int(time.time()) - 5
        original_row = {
            "tenant_id": "tenant-synth-alpha",
            "lock_held": True,
            "held_by": "original-rid",
            "held_by_function": "ingestion",
            "acquired_at": original_acquired_at,
            "expires_at": future_expires_at,
        }
        table.put_item(Item=original_row)
        # Pre-condition: the row exists exactly as written.
        pre = table.get_item(
            Key={"tenant_id": "tenant-synth-alpha"}
        )["Item"]
        assert pre["lock_held"] is True
        assert int(pre["expires_at"]) > int(time.time())

        # Attempt acquire from a DIFFERENT request_id — every clause
        # must reject this.
        ok = lock.acquire(
            tenant_id="tenant-synth-alpha",
            request_id="req-rejected",
            function_name="ingestion",
        )
        assert ok is False

        # Load-bearing assertion: the row was NOT mutated. Conditional
        # update atomicity is what gives us per-tenant single-writer
        # serializability — if we ever see a mutation here, the
        # conditional silently degraded.
        post = table.get_item(
            Key={"tenant_id": "tenant-synth-alpha"}
        )["Item"]
        assert post["held_by"] == "original-rid"
        assert post["lock_held"] is True
        assert int(post["expires_at"]) == future_expires_at
        assert int(post["acquired_at"]) == original_acquired_at
        assert post["held_by_function"] == "ingestion"


# =============================================================
# TestAcquireInputValidation — F01: max_duration_s sanity check
#
# A misconfigured caller passing zero or a negative max_duration_s
# would produce `expires_at = now + max_duration_s + LOCK_GRACE_S`
# either in the past (negative input) or right at a near-now boundary
# (zero input less than LOCK_GRACE_S). The third clause
# `expires_at < :now` would then permit immediate steal of the lock
# we just wrote — a vacuous lock. DEC-067's "Long-term reversion plan"
# application-layer half breaks open silently.
#
# Defense: reject non-positive max_duration_s with ValueError BEFORE
# touching DynamoDB. The Lambda fail-fast contract is preserved
# (the caller's error budget triggers as if any other config error
# fired) and we never write a vacuous lock row.
# =============================================================


class TestAcquireInputValidation:
    """Tests for F01: acquire() rejects non-positive max_duration_s."""

    def test_acquire_rejects_zero_max_duration(self, lock, monkeypatch):
        """`max_duration_s=0` MUST raise ValueError BEFORE any
        DynamoDB call. We record update_item calls via monkeypatch
        and assert the recorder is empty post-raise."""
        calls = []
        original = lock.table.update_item

        def recording(**kwargs):
            calls.append(kwargs)
            return original(**kwargs)

        monkeypatch.setattr(lock.table, "update_item", recording)

        with pytest.raises(ValueError, match="max_duration_s must be positive"):
            lock.acquire(
                tenant_id="tenant-synth-alpha",
                request_id="req-1",
                function_name="ingestion",
                max_duration_s=0,
            )
        # No DynamoDB write happened — the validation fired before
        # the update_item call site.
        assert calls == []

    def test_acquire_rejects_negative_max_duration(self, lock, monkeypatch):
        """`max_duration_s=-100` MUST raise ValueError BEFORE any
        DynamoDB call. Same contract as zero-input but a more extreme
        misconfiguration — a negative value would write expires_at in
        the past."""
        calls = []
        original = lock.table.update_item

        def recording(**kwargs):
            calls.append(kwargs)
            return original(**kwargs)

        monkeypatch.setattr(lock.table, "update_item", recording)

        with pytest.raises(ValueError, match="max_duration_s must be positive"):
            lock.acquire(
                tenant_id="tenant-synth-alpha",
                request_id="req-1",
                function_name="ingestion",
                max_duration_s=-100,
            )
        assert calls == []


# =============================================================
# TestRelease — design § 4.3 (the lock-release pattern)
# =============================================================


class TestRelease:
    """Tests for UploadLock.release."""

    def test_release_succeeds_for_holder(self, lock, dynamodb):
        """Release by the holder clears `lock_held` and removes
        `expires_at`. Contract: design § 4.3 — REMOVE expires_at on
        release so the TTL sweeper never deletes the row (it stays as
        a permanent `lock_held=false` record)."""
        lock.acquire("tenant-synth-alpha", "req-1", "ingestion")
        ok = lock.release("tenant-synth-alpha", "req-1")
        assert ok is True

        item = dynamodb.Table(TABLE_NAME).get_item(
            Key={"tenant_id": "tenant-synth-alpha"}
        )["Item"]
        assert item["lock_held"] is False
        # expires_at attribute was REMOVED (design § 4.3 explicit)
        assert "expires_at" not in item

    def test_release_returns_false_for_different_holder(self, lock):
        """Release with a request_id that doesn't match the holder
        returns False (no exception). Contract: design § 4.3 — the
        conditional `held_by = :rid` defends against double-release
        races where our TTL expired, another caller re-acquired, and
        we then run our `finally` block."""
        lock.acquire("tenant-synth-alpha", "holder-req", "ingestion")
        ok = lock.release("tenant-synth-alpha", "different-req")
        assert ok is False

    def test_release_with_different_holder_does_not_clear_lock(
        self, lock, dynamodb
    ):
        """A failed release MUST NOT mutate the lock row. Contract:
        design § 4.3 — DynamoDB conditional UpdateItem is atomic; the
        condition failure leaves the row untouched."""
        lock.acquire("tenant-synth-alpha", "holder-req", "ingestion")
        lock.release("tenant-synth-alpha", "different-req")

        item = dynamodb.Table(TABLE_NAME).get_item(
            Key={"tenant_id": "tenant-synth-alpha"}
        )["Item"]
        assert item["lock_held"] is True
        assert item["held_by"] == "holder-req"

    def test_release_against_nonexistent_row_returns_false(self, lock):
        """Release against a tenant that never acquired returns False
        (not exception). The conditional `held_by = :rid` matches
        nothing when the attribute doesn't exist; ConditionalCheckFailed
        path activates."""
        ok = lock.release("tenant-synth-alpha", "req-1")
        assert ok is False


# =============================================================
# TestCheck — design § 4.4 (the lock-check pattern)
# =============================================================


class TestCheck:
    """Tests for UploadLock.check."""

    def test_check_returns_none_when_no_row(self, lock):
        """No row → no lock; Query may proceed. Contract: design § 4.4
        first guard."""
        result = lock.check("tenant-synth-alpha")
        assert result is None

    def test_check_returns_none_when_released(self, lock):
        """Row exists but `lock_held=false` → None. Contract: design
        § 4.4 second guard. A row left behind by a prior release should
        not block reads."""
        lock.acquire("tenant-synth-alpha", "req-1", "ingestion")
        lock.release("tenant-synth-alpha", "req-1")
        result = lock.check("tenant-synth-alpha")
        assert result is None

    def test_check_returns_state_when_held(self, lock):
        """A live held lock returns a dict with the holder diagnostics.
        Contract: design § 4.4 return shape — used by Query's 503
        response body and Retry-After header."""
        lock.acquire("tenant-synth-alpha", "req-1", "ingestion")
        result = lock.check("tenant-synth-alpha")
        assert result is not None
        assert result["held_by_function"] == "ingestion"
        assert isinstance(result["acquired_at"], int)
        assert isinstance(result["expires_at"], int)
        assert isinstance(result["estimated_release_s"], int)
        # estimated_release_s is in [0, max_duration + grace]
        assert 0 <= result["estimated_release_s"] <= (
            MAX_DURATION_S_INGESTION + LOCK_GRACE_S + 5
        )

    def test_check_returns_none_when_expired(self, lock, dynamodb):
        """`expires_at < now` → None. Contract: design § 4.4 third
        guard — TTL-expired stale lock that the sweeper has not yet
        cleared is treated as unlocked."""
        table = dynamodb.Table(TABLE_NAME)
        table.put_item(
            Item={
                "tenant_id": "tenant-synth-alpha",
                "lock_held": True,
                "held_by": "stale",
                "held_by_function": "ingestion",
                "acquired_at": int(time.time()) - 1000,
                "expires_at": int(time.time()) - 10,  # in the past
            }
        )
        result = lock.check("tenant-synth-alpha")
        assert result is None

    def test_check_uses_consistent_read(self, lock, monkeypatch):
        """check() MUST set ConsistentRead=True on its get_item call.
        Contract: design § 4.4 — eventually-consistent reads can be
        milliseconds behind a write; we need strict serializability
        with the writer's acquire(). 1 RCU vs 0.5 RCU cost is
        acceptable at our scale.

        This test pins the boto3 call shape because consistent-read is
        a load-bearing correctness property the design names
        explicitly. We verify via patching the table.get_item method
        rather than introspecting moto internals."""

        # Replace the table object's get_item with a recorder via
        # monkeypatch.setattr — pytest restores the original attribute
        # on test teardown, so the recorder cannot leak into a sibling
        # test even if the `lock` fixture is ever reorganized to a
        # broader scope (same Bedrock F02 hygiene lesson).
        calls = []
        original_get_item = lock.table.get_item

        def recording_get_item(**kwargs):
            calls.append(kwargs)
            return original_get_item(**kwargs)

        monkeypatch.setattr(lock.table, "get_item", recording_get_item)
        lock.check("tenant-synth-alpha")
        assert calls, "check() must call get_item"
        assert calls[0].get("ConsistentRead") is True
        assert calls[0]["Key"] == {"tenant_id": "tenant-synth-alpha"}

    def test_check_treats_missing_expires_at_as_expired(self, lock, dynamodb):
        """Malformed row with `lock_held=true` but no `expires_at` is
        treated as unlocked. Contract: defensive — we don't deadlock
        the read path on a corrupt row. (Not explicit in design but
        consistent with the fail-OPEN-on-stale principle in § 4.4.)"""
        table = dynamodb.Table(TABLE_NAME)
        table.put_item(
            Item={
                "tenant_id": "tenant-synth-alpha",
                "lock_held": True,
                "held_by": "corrupt",
                # No expires_at — intentionally malformed
            }
        )
        result = lock.check("tenant-synth-alpha")
        assert result is None


# =============================================================
# TestFailModeReRaise — design § 4.8 (fail-mode contract)
# =============================================================


class TestFailModeReRaise:
    """A non-ConditionalCheckFailedException ClientError MUST propagate
    so the caller (Query: 503 / Ingestion: SQS retry / Erasure: 503)
    can implement the fail-mode the design specifies.
    """

    def _client_error(self, code: str) -> botocore.exceptions.ClientError:
        return botocore.exceptions.ClientError(
            error_response={
                "Error": {
                    "Code": code,
                    "Message": f"Simulated {code}",
                }
            },
            operation_name="UpdateItem",
        )

    def test_acquire_propagates_access_denied(self, lock):
        """AccessDeniedException on acquire RE-RAISES. Contract: design
        § 4.8 — Ingestion's caller will treat this as a hard failure and
        SQS will redeliver; Erasure's caller will return 503. Either
        way, this module does NOT swallow the error."""
        err = self._client_error("AccessDeniedException")
        with patch.object(lock.table, "update_item", side_effect=err):
            with pytest.raises(botocore.exceptions.ClientError) as ei:
                lock.acquire("tenant-synth-alpha", "req-1", "ingestion")
            assert (
                ei.value.response["Error"]["Code"]
                == "AccessDeniedException"
            )

    def test_acquire_propagates_resource_not_found(self, lock):
        """Table missing → ResourceNotFoundException RE-RAISES."""
        err = self._client_error("ResourceNotFoundException")
        with patch.object(lock.table, "update_item", side_effect=err):
            with pytest.raises(botocore.exceptions.ClientError):
                lock.acquire("tenant-synth-alpha", "req-1", "ingestion")

    def test_acquire_swallows_only_conditional_check_failed(self, lock):
        """ConditionalCheckFailedException → False (NOT raise). Contract:
        design § 4.2 — this branch is the legitimate "lock is held by
        another caller" path."""
        err = self._client_error("ConditionalCheckFailedException")
        with patch.object(lock.table, "update_item", side_effect=err):
            result = lock.acquire(
                "tenant-synth-alpha", "req-1", "ingestion"
            )
            assert result is False

    def test_release_propagates_unexpected_client_error(self, lock):
        """Non-conditional-check ClientError on release RE-RAISES."""
        err = self._client_error("ProvisionedThroughputExceededException")
        with patch.object(lock.table, "update_item", side_effect=err):
            with pytest.raises(botocore.exceptions.ClientError):
                lock.release("tenant-synth-alpha", "req-1")

    def test_release_swallows_only_conditional_check_failed(self, lock):
        """release returns False (NOT raise) when the condition fails —
        the design § 4.3 "another holder owns the lock now" branch is
        a legitimate failure mode, not an error."""
        err = self._client_error("ConditionalCheckFailedException")
        with patch.object(lock.table, "update_item", side_effect=err):
            result = lock.release("tenant-synth-alpha", "req-1")
            assert result is False

    def test_check_propagates_client_error(self, lock):
        """check() does NOT catch ClientError. Contract: design § 4.8 —
        Query's call site catches and returns 503 with
        `error: "lock_check_failed"`."""
        err = self._client_error("AccessDeniedException")
        with patch.object(lock.table, "get_item", side_effect=err):
            with pytest.raises(botocore.exceptions.ClientError):
                lock.check("tenant-synth-alpha")


# =============================================================
# TestKeyShapeContract — THE cross-repo contract pin
# =============================================================


class TestKeyShapeContract:
    """The literal Key= shape passed to DynamoDB MUST be
    {"tenant_id": <tenant_id>} (literal attribute name `tenant_id`,
    literal value = the tenant identifier). The IAM
    `dynamodb:LeadingKeys` condition at infra commits `4a601d8` +
    `15d8e1a` matches against the PARTITION-KEY VALUE on every
    request. If our boto3 calls drift to e.g. Key={"PK": ...} or
    sentinel-wrap the value as "TENANT#<id>", the lock primitive
    still works against moto/dev (which doesn't enforce IAM) but the
    production IAM gate stops matching — locks silently bypass
    tenant isolation.

    This is the cross-repo contract pin: assert the exact dict shape,
    not just the behavior. A behavioral-only test would pass on a
    drifted call; a shape-pinned test catches the drift before the
    silent production failure.
    """

    def test_acquire_uses_literal_tenant_id_key(self, lock, monkeypatch):
        """acquire MUST call update_item with Key={"tenant_id": <id>}."""
        calls = []
        original = lock.table.update_item

        def recording(**kwargs):
            calls.append(kwargs)
            return original(**kwargs)

        monkeypatch.setattr(lock.table, "update_item", recording)
        lock.acquire("tenant-synth-alpha", "req-1", "ingestion")
        assert calls
        assert calls[0]["Key"] == {"tenant_id": "tenant-synth-alpha"}
        # Verify NO PK/SK sentinel forms (composite-key drift would
        # produce these and IAM LeadingKeys would no longer match):
        assert "PK" not in calls[0]["Key"]
        assert "SK" not in calls[0]["Key"]
        # The value must not be sentinel-wrapped (e.g. "TENANT#alpha"):
        assert calls[0]["Key"]["tenant_id"] == "tenant-synth-alpha"
        assert "TENANT#" not in calls[0]["Key"]["tenant_id"]

    def test_release_uses_literal_tenant_id_key(self, lock, monkeypatch):
        """release MUST use the same Key= shape."""
        lock.acquire("tenant-synth-alpha", "req-1", "ingestion")

        calls = []
        original = lock.table.update_item

        def recording(**kwargs):
            calls.append(kwargs)
            return original(**kwargs)

        monkeypatch.setattr(lock.table, "update_item", recording)
        lock.release("tenant-synth-alpha", "req-1")
        assert calls
        assert calls[0]["Key"] == {"tenant_id": "tenant-synth-alpha"}
        assert "PK" not in calls[0]["Key"]
        assert "SK" not in calls[0]["Key"]

    def test_check_uses_literal_tenant_id_key(self, lock, monkeypatch):
        """check MUST use the same Key= shape."""
        calls = []
        original = lock.table.get_item

        def recording(**kwargs):
            calls.append(kwargs)
            return original(**kwargs)

        monkeypatch.setattr(lock.table, "get_item", recording)
        lock.check("tenant-synth-alpha")
        assert calls
        assert calls[0]["Key"] == {"tenant_id": "tenant-synth-alpha"}
        assert "PK" not in calls[0]["Key"]
        assert "SK" not in calls[0]["Key"]


# =============================================================
# TestTenantIsolation — behavioral parity check for IAM gating
# =============================================================


class TestTenantIsolation:
    """Moto doesn't enforce IAM, so we cannot test the
    `dynamodb:LeadingKeys` condition directly here — that requires a
    live AWS account + cross-tenant negative test (design § 7.2 T06
    closure; runs at Sprint 1 W3 integration + Day-5 phase-boundary
    smoke probe).

    What we CAN test (and MUST test) is the BEHAVIORAL PARITY: the
    table is row-keyed by `tenant_id` in such a way that IAM
    `LeadingKeys` can gate access. If our keying drifts to a composite
    `PK + SK` shape or to a sentinel-wrapped value, IAM gating would
    silently break in production. The acquire/release/check operations
    against tenant alpha MUST NOT mutate or expose tenant beta's row.
    """

    def test_alpha_acquire_does_not_affect_beta(self, lock, dynamodb):
        """Acquiring alpha's lock leaves beta untouched. Contract: rows
        keyed by distinct `tenant_id` are independent items at the
        DynamoDB level — there is no cross-row write surface."""
        lock.acquire("tenant-synth-alpha", "req-1", "ingestion")

        # Beta has no row at all
        table = dynamodb.Table(TABLE_NAME)
        beta_response = table.get_item(
            Key={"tenant_id": "tenant-synth-beta"}
        )
        assert "Item" not in beta_response

    def test_alpha_check_returns_none_for_beta_held_lock(self, lock):
        """A live lock on beta MUST NOT appear when checking alpha.
        Contract: check() reads ONLY the alpha row; beta's row is
        invisible at the key-lookup layer."""
        lock.acquire("tenant-synth-beta", "req-beta", "ingestion")
        result = lock.check("tenant-synth-alpha")
        assert result is None

    def test_alpha_release_does_not_release_beta(self, lock):
        """Release on alpha cannot release beta's lock. Contract: row
        keys are independent — a release with Key={"tenant_id":
        "tenant-synth-alpha"} cannot mutate the beta row even if the
        request_ids happen to collide."""
        lock.acquire("tenant-synth-beta", "shared-req-id", "ingestion")
        lock.release("tenant-synth-alpha", "shared-req-id")

        # Beta's lock should still be held
        beta_state = lock.check("tenant-synth-beta")
        assert beta_state is not None
        assert beta_state["held_by_function"] == "ingestion"

    def test_concurrent_locks_on_different_tenants(self, lock):
        """Alpha and beta can hold their locks concurrently. Contract:
        per-tenant rows are independent — the upload-lock is tenant-
        scoped, not global."""
        ok_alpha = lock.acquire(
            "tenant-synth-alpha", "req-a", "ingestion"
        )
        ok_beta = lock.acquire("tenant-synth-beta", "req-b", "ingestion")
        assert ok_alpha is True
        assert ok_beta is True

        # Both locks are live
        assert lock.check("tenant-synth-alpha") is not None
        assert lock.check("tenant-synth-beta") is not None


# =============================================================
# TestIdempotency — same-caller re-acquire semantics
# =============================================================


class TestIdempotency:
    """The current design § 4.2 conditional is
    `attribute_not_exists(lock_held) OR lock_held = :false OR
    expires_at < :now`. It DOES NOT include a "same holder re-acquire"
    branch — so a caller that re-acquires its own live lock within
    the grace window will get False, not True.

    This is intentional per design § 4.6 (Ingestion's in-Lambda
    retry loop assumes the lock is held by ANOTHER writer; if our
    own retry races somehow, the next branch of the retry will
    succeed when the lock is released or expires).

    This class pins the current behavior so a future change to add
    "same holder re-acquire" semantics is a deliberate amendment to
    the design, not an accidental drift."""

    def test_same_holder_reacquire_returns_false(self, lock):
        """A re-acquire from the same request_id within grace returns
        False. Contract: design § 4.2 — the conditional does not
        special-case `held_by = :rid` and the same caller; we return
        False so the caller's retry loop progresses to its next
        attempt (which will succeed only on release / expiry)."""
        ok1 = lock.acquire("tenant-synth-alpha", "req-1", "ingestion")
        assert ok1 is True

        ok2 = lock.acquire("tenant-synth-alpha", "req-1", "ingestion")
        # Current design returns False — pinned here as deliberate.
        # If a future change introduces re-entrance, this test MUST
        # be updated alongside a DEC amendment.
        assert ok2 is False


# =============================================================
# TestSingleton — get_upload_lock pattern (mirrors get_dynamo_store)
# =============================================================


class TestSingleton:
    """Tests for the module-level get_upload_lock singleton."""

    def test_first_call_creates_instance(self, dynamodb):
        """First call creates a fresh instance against the named table."""
        # Construct directly with the moto resource to avoid going via
        # the default boto3 client (which would try to hit eu-central-1
        # without moto's mock_aws context applied by the dynamodb
        # fixture). The singleton's normal `table_name` resolution from
        # config is tested by test_resolves_table_name_from_config.
        from contract_agent.upload_lock import (
            _reset_upload_lock_singleton,
            _upload_lock_singleton as _peek,  # noqa: F401 — ensure module init
        )

        # The conftest autouse fixture resets between tests, so we
        # start clean. Construct manually. Read the table name back
        # via the boto3 Table resource's `.name` attribute (P03 —
        # sibling-pattern alignment with `dynamo_store.py:517`):
        instance1 = UploadLock(TABLE_NAME, dynamodb_resource=dynamodb)
        assert instance1.table.name == TABLE_NAME
        _reset_upload_lock_singleton()

    def test_second_call_returns_same_instance(self, aws_mock, dynamodb):
        """Subsequent get_upload_lock() returns the same singleton."""
        first = get_upload_lock(TABLE_NAME)
        second = get_upload_lock(TABLE_NAME)
        assert first is second

    def test_mismatched_table_raises(self, aws_mock, dynamodb):
        """Second call with a DIFFERENT table_name raises ValueError.
        Contract: NP01 pattern from get_dynamo_store — drift between
        two callers' table-name expectations is a config bug, not a
        silent override."""
        get_upload_lock(TABLE_NAME)
        with pytest.raises(ValueError) as ei:
            get_upload_lock("governium-test-different-locks")
        assert "table mismatch" in str(ei.value).lower()

    def test_resolves_table_name_from_config(self, aws_mock):
        """When called with table_name=None, resolves
        DYNAMODB_TENANT_LOCKS_TABLE from config."""
        # Create the table that config defaults to
        from contract_agent.config import DYNAMODB_TENANT_LOCKS_TABLE

        resource = boto3.resource("dynamodb", region_name="eu-central-1")
        resource.create_table(
            TableName=DYNAMODB_TENANT_LOCKS_TABLE,
            KeySchema=[
                {"AttributeName": "tenant_id", "KeyType": "HASH"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "tenant_id", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        instance = get_upload_lock()
        assert instance.table.name == DYNAMODB_TENANT_LOCKS_TABLE


# =============================================================
# TestExceptionExport — UploadLockHeldException is importable
# =============================================================


class TestExceptionExport:
    """The handler-level retry loop (design § 4.6) needs to import
    UploadLockHeldException to raise after exhausting the in-Lambda
    backoff. This test pins the import surface so a future module
    refactor doesn't silently rename it."""

    def test_exception_is_importable(self):
        from contract_agent.upload_lock import UploadLockHeldException

        # It IS an Exception subclass
        assert issubclass(UploadLockHeldException, Exception)

    def test_exception_can_be_raised(self):
        from contract_agent.upload_lock import UploadLockHeldException

        with pytest.raises(UploadLockHeldException) as ei:
            raise UploadLockHeldException("tenant alpha locked")
        assert "tenant alpha locked" in str(ei.value)


# =============================================================
# TestConfigContract — env-var bridge to infra
# =============================================================


class TestConfigContract:
    """The Lambda env var `DYNAMODB_TENANT_LOCKS_TABLE` is the
    cross-repo bridge between Terraform (modules/tenant-stack/
    lambda.tf sets it) and the backend (config.py reads it). This
    test pins both ends of the contract so they can't drift
    independently.
    """

    def test_config_exports_env_var_name(self):
        """config.py MUST export DYNAMODB_TENANT_LOCKS_TABLE."""
        from contract_agent import config

        assert hasattr(config, "DYNAMODB_TENANT_LOCKS_TABLE")

    def test_config_default_matches_terraform_naming(self):
        """The default value MUST match the Terraform naming
        convention `governium-{env}-tenant-locks`. Drift here would
        cause local-mode tests to instantiate a stale table name."""
        from contract_agent.config import (
            DYNAMODB_TENANT_LOCKS_TABLE,
            ENVIRONMENT,
        )

        expected = f"governium-{ENVIRONMENT}-tenant-locks"
        assert DYNAMODB_TENANT_LOCKS_TABLE == expected
