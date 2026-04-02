"""
Tests for fidic_agent/state/dynamo_store.py — DynamoDB-backed store.

Run from project root:
    python -m pytest tests/test_dynamo_store.py -v

What these tests verify:
    - Session save/load roundtrip preserves messages
    - Missing sessions return empty list (not exception)
    - Session save is idempotent (overwrite existing)
    - Audit records use correct PK/SK pattern
    - Session TTL is ~24 hours, audit TTL is ~90 days
    - Audit trail is returned sorted chronologically
    - Session deletion is idempotent
    - Tenant isolation: tenant A cannot see tenant B's data
    - Complex content blocks (tool_use, tool_result) survive roundtrip
"""

import json
import time
from datetime import datetime, timezone, timedelta

import boto3
import pytest
from moto import mock_aws

from fidic_agent.state.dynamo_store import (
    DynamoStore,
    SESSION_TTL_HOURS,
    AUDIT_TTL_DAYS,
)

TABLE_NAME = "governium-test-tenant-data"


@pytest.fixture
def aws_mock():
    """Activate moto AWS mock for the entire test."""
    with mock_aws():
        yield


@pytest.fixture
def dynamodb(aws_mock):
    """Create a mocked DynamoDB table matching the real schema."""
    resource = boto3.resource("dynamodb", region_name="eu-central-1")
    resource.create_table(
        TableName=TABLE_NAME,
        KeySchema=[
            {"AttributeName": "PK", "KeyType": "HASH"},
            {"AttributeName": "SK", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "PK", "AttributeType": "S"},
            {"AttributeName": "SK", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    return resource


@pytest.fixture
def store(dynamodb):
    """DynamoStore instance backed by the mocked table."""
    return DynamoStore(TABLE_NAME, dynamodb_resource=dynamodb)


# =============================================================
# Session save/load roundtrip
# =============================================================

class TestSessionRoundtrip:
    """Tests for save_session + load_session data integrity."""

    def test_save_and_load_messages(self, store):
        """Messages saved to DynamoDB must be loadable and identical.
        Contract: conversation state must survive persistence without
        data loss or corruption."""
        messages = [
            {"role": "user", "content": "What is Sub-Clause 8.5?"},
            {"role": "assistant", "content": "Sub-Clause 8.5 covers..."},
        ]
        store.save_session("tenant-1", "sess-1", messages)
        loaded = store.load_session("tenant-1", "sess-1")

        assert len(loaded) == 2
        assert loaded[0]["role"] == "user"
        assert loaded[0]["content"] == "What is Sub-Clause 8.5?"
        assert loaded[1]["role"] == "assistant"
        assert loaded[1]["content"] == "Sub-Clause 8.5 covers..."

    def test_load_nonexistent_session(self, store):
        """Loading a session that doesn't exist returns empty list.
        Contract: new conversations start empty. A missing session is
        normal (first message), not an error condition."""
        loaded = store.load_session("tenant-1", "does-not-exist")
        assert loaded == []

    def test_save_overwrites_existing_session(self, store):
        """Saving to the same session_id overwrites previous messages.
        Contract: save_session is idempotent — the latest state wins.
        DynamoDB PutItem replaces the entire item on key match."""
        store.save_session("tenant-1", "sess-1", [
            {"role": "user", "content": "first message"},
        ])
        store.save_session("tenant-1", "sess-1", [
            {"role": "user", "content": "replaced message"},
        ])
        loaded = store.load_session("tenant-1", "sess-1")

        assert len(loaded) == 1
        assert loaded[0]["content"] == "replaced message"

    def test_complex_content_blocks_roundtrip(self, store):
        """Messages with tool_use and tool_result content blocks must
        survive serialization.
        Contract: Anthropic API responses include complex nested structures
        (tool_use blocks, tool_result dicts). These must persist without
        losing fields or changing types."""
        messages = [
            {"role": "user", "content": "Check clause 8.5"},
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Let me search for that."},
                    {
                        "type": "tool_use",
                        "id": "toolu_abc123",
                        "name": "search_contract",
                        "input": {"query": "clause 8.5 extension of time"},
                    },
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_abc123",
                        "content": json.dumps({
                            "results": [{"text": "8.5 states...", "confidence": "HIGH"}],
                        }),
                    },
                ],
            },
        ]
        store.save_session("tenant-1", "sess-complex", messages)
        loaded = store.load_session("tenant-1", "sess-complex")

        assert len(loaded) == 3
        # Verify tool_use block survived
        assistant_content = loaded[1]["content"]
        assert isinstance(assistant_content, list)
        assert assistant_content[1]["type"] == "tool_use"
        assert assistant_content[1]["name"] == "search_contract"
        assert assistant_content[1]["input"]["query"] == "clause 8.5 extension of time"
        # Verify tool_result block survived
        user_content = loaded[2]["content"]
        assert isinstance(user_content, list)
        assert user_content[0]["type"] == "tool_result"
        assert user_content[0]["tool_use_id"] == "toolu_abc123"


# =============================================================
# TTL values
# =============================================================

class TestTTL:
    """Tests for TTL attribute correctness."""

    def test_session_ttl_is_24_hours(self, store, dynamodb):
        """Session TTL must be ~24 hours from now.
        Contract (whitepaper Section 9): sessions are ephemeral
        conversation state, not a record of truth."""
        store.save_session("tenant-1", "sess-ttl", [{"role": "user", "content": "hi"}])

        table = dynamodb.Table(TABLE_NAME)
        response = table.get_item(Key={"PK": "TENANT#tenant-1", "SK": "SESSION#sess-ttl"})
        item = response["Item"]

        expected_ttl = int((datetime.now(timezone.utc) + timedelta(hours=SESSION_TTL_HOURS)).timestamp())
        # Allow 5 seconds of drift for test execution time
        assert abs(int(item["ttl"]) - expected_ttl) < 5

    def test_audit_ttl_is_90_days(self, store, dynamodb):
        """Audit TTL must be ~90 days from now.
        Contract (whitepaper Section 9): high-risk AI-generated legal
        documents require extended audit trail retention."""
        record = {"model": "claude-opus-4-6", "content_hash": "abc123"}
        store.append_audit("tenant-1", "sess-ttl", record)

        table = dynamodb.Table(TABLE_NAME)
        response = table.query(
            KeyConditionExpression=boto3.dynamodb.conditions.Key("PK").eq("TENANT#tenant-1")
        )
        audit_item = [i for i in response["Items"] if i["SK"].startswith("AUDIT#")][0]

        expected_ttl = int((datetime.now(timezone.utc) + timedelta(days=AUDIT_TTL_DAYS)).timestamp())
        assert abs(int(audit_item["ttl"]) - expected_ttl) < 5


# =============================================================
# Audit records
# =============================================================

class TestAuditRecords:
    """Tests for append_audit and get_session_audit_trail."""

    def test_audit_pk_sk_pattern(self, store, dynamodb):
        """Audit PK must be TENANT#{tenant_id}, SK must be AUDIT#{session_id}#{timestamp}.
        Contract: single-table design PK/SK convention. SK includes timestamp
        for chronological ordering and collision avoidance."""
        record = {"model": "claude-opus-4-6", "content_hash": "abc"}
        store.append_audit("tenant-1", "sess-1", record)

        table = dynamodb.Table(TABLE_NAME)
        response = table.query(
            KeyConditionExpression=boto3.dynamodb.conditions.Key("PK").eq("TENANT#tenant-1")
        )
        items = [i for i in response["Items"] if i["SK"].startswith("AUDIT#")]

        assert len(items) == 1
        assert items[0]["PK"] == "TENANT#tenant-1"
        assert items[0]["SK"].startswith("AUDIT#sess-1#")
        # SK should contain an ISO timestamp after the session_id
        sk_parts = items[0]["SK"].split("#", 2)
        assert len(sk_parts) == 3  # AUDIT, sess-1, timestamp

    def test_audit_fields_are_top_level(self, store, dynamodb):
        """Audit record fields must be stored as top-level DynamoDB attributes.
        Contract: enables future GSI queries on specific fields (e.g., model)
        without parsing nested JSON."""
        record = {
            "model": "claude-opus-4-6",
            "content_hash": "deadbeef",
            "content_length": 42,
        }
        store.append_audit("tenant-1", "sess-1", record)

        table = dynamodb.Table(TABLE_NAME)
        response = table.query(
            KeyConditionExpression=boto3.dynamodb.conditions.Key("PK").eq("TENANT#tenant-1")
        )
        item = [i for i in response["Items"] if i["SK"].startswith("AUDIT#")][0]

        assert item["model"] == "claude-opus-4-6"
        assert item["content_hash"] == "deadbeef"
        assert int(item["content_length"]) == 42

    def test_get_audit_trail_sorted_chronologically(self, store):
        """Audit trail must be returned in chronological order.
        Contract: audit review requires time-ordered events. SK contains
        the timestamp, so lexicographic sort = chronological sort."""
        for i in range(3):
            record = {"model": "claude-opus-4-6", "sequence": str(i)}
            store.append_audit("tenant-1", "sess-1", record)
            time.sleep(0.01)  # Ensure distinct timestamps

        trail = store.get_session_audit_trail("tenant-1", "sess-1")

        assert len(trail) == 3
        # Verify chronological order via SK
        sks = [item["SK"] for item in trail]
        assert sks == sorted(sks)
        # Verify sequence preserved
        assert trail[0]["sequence"] == "0"
        assert trail[2]["sequence"] == "2"

    def test_get_audit_trail_empty_session(self, store):
        """Querying audit trail for a session with no audits returns empty list.
        Contract: no audits is a valid state (session just started)."""
        trail = store.get_session_audit_trail("tenant-1", "no-audits")
        assert trail == []

    def test_audit_trail_scoped_to_session(self, store):
        """Audit trail for session A must not include session B's records.
        Contract: get_session_audit_trail uses SK begins_with to scope
        to a specific session_id."""
        store.append_audit("tenant-1", "sess-A", {"note": "A"})
        store.append_audit("tenant-1", "sess-B", {"note": "B"})

        trail_a = store.get_session_audit_trail("tenant-1", "sess-A")
        trail_b = store.get_session_audit_trail("tenant-1", "sess-B")

        assert len(trail_a) == 1
        assert trail_a[0]["note"] == "A"
        assert len(trail_b) == 1
        assert trail_b[0]["note"] == "B"


# =============================================================
# Session deletion
# =============================================================

class TestDeleteSession:
    """Tests for delete_session behavior."""

    def test_delete_removes_session(self, store):
        """Deleting a session makes it unloadable.
        Contract: GDPR erasure — deleted data must not be retrievable."""
        store.save_session("tenant-1", "sess-del", [{"role": "user", "content": "bye"}])
        store.delete_session("tenant-1", "sess-del")
        loaded = store.load_session("tenant-1", "sess-del")
        assert loaded == []

    def test_delete_nonexistent_is_idempotent(self, store):
        """Deleting a nonexistent session must not raise.
        Contract: DynamoDB DeleteItem is naturally idempotent. GDPR
        erasure must be safe to retry without error handling."""
        store.delete_session("tenant-1", "never-existed")  # Should not raise


# =============================================================
# Tenant isolation
# =============================================================

class TestTenantIsolation:
    """Tests for tenant data isolation."""

    def test_tenant_a_cannot_see_tenant_b_sessions(self, store):
        """Loading tenant A's session as tenant B returns empty.
        Contract: PK=TENANT#{tenant_id} ensures all queries are scoped.
        A GetItem with the wrong PK returns nothing."""
        store.save_session("tenant-A", "shared-name", [
            {"role": "user", "content": "tenant A data"},
        ])
        store.save_session("tenant-B", "shared-name", [
            {"role": "user", "content": "tenant B data"},
        ])

        loaded_a = store.load_session("tenant-A", "shared-name")
        loaded_b = store.load_session("tenant-B", "shared-name")

        assert loaded_a[0]["content"] == "tenant A data"
        assert loaded_b[0]["content"] == "tenant B data"

        # Tenant C has no data
        loaded_c = store.load_session("tenant-C", "shared-name")
        assert loaded_c == []

    def test_tenant_a_cannot_see_tenant_b_audits(self, store):
        """Querying tenant A's audit trail does not return tenant B's records.
        Contract: audit trail query uses PK=TENANT#{tenant_id}, which
        scopes all results to a single tenant."""
        store.append_audit("tenant-A", "sess-1", {"note": "A"})
        store.append_audit("tenant-B", "sess-1", {"note": "B"})

        trail_a = store.get_session_audit_trail("tenant-A", "sess-1")
        trail_b = store.get_session_audit_trail("tenant-B", "sess-1")

        assert len(trail_a) == 1
        assert trail_a[0]["note"] == "A"
        assert len(trail_b) == 1
        assert trail_b[0]["note"] == "B"
