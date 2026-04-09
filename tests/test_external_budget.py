"""
Tests for contract_agent/data/external/budget.py — per-session and
per-tenant monthly budget counters for external case-law search.

Covers DEC-051 (cap independence) and the atomic-increment race
safety discussion in budget.py's module docstring.

Run from project root:
    python -m pytest tests/test_external_budget.py -v
"""
from __future__ import annotations

from datetime import datetime, timezone

import boto3
import pytest
from moto import mock_aws

from contract_agent.data.external.budget import (
    BudgetExhaustedError,
    ExternalBudgetStore,
)

TABLE_NAME = "governium-test-tenant-data"


@pytest.fixture
def aws_mock():
    with mock_aws():
        yield


@pytest.fixture
def dynamodb(aws_mock):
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
    # Pre-create a session item so the budget counter has something
    # to hang off. The handler path guarantees this in production
    # (save_session runs before the first external call on a session).
    resource.Table(TABLE_NAME).put_item(Item={
        "PK": "TENANT#t1",
        "SK": "SESSION#s1",
        "messages": "[]",
    })
    return resource


@pytest.fixture
def budget(dynamodb):
    return ExternalBudgetStore(TABLE_NAME, dynamodb_resource=dynamodb)


# =============================================================
# Per-session counter
# =============================================================


class TestSessionCounter:
    def test_initial_count_is_zero(self, budget):
        assert budget.get_session_external_count("t1", "s1") == 0

    def test_atomic_increment_returns_post_value(self, budget):
        new_val = budget.increment_session_external_count_atomic(
            "t1", "s1", limit=3
        )
        assert new_val == 1

    def test_three_increments_then_cap(self, budget):
        for expected in (1, 2, 3):
            got = budget.increment_session_external_count_atomic(
                "t1", "s1", limit=3
            )
            assert got == expected
        with pytest.raises(BudgetExhaustedError) as exc_info:
            budget.increment_session_external_count_atomic(
                "t1", "s1", limit=3
            )
        assert exc_info.value.scope == "session"
        assert exc_info.value.limit == 3

    def test_session_isolation(self, budget, dynamodb):
        dynamodb.Table(TABLE_NAME).put_item(Item={
            "PK": "TENANT#t1",
            "SK": "SESSION#s2",
            "messages": "[]",
        })
        budget.increment_session_external_count_atomic("t1", "s1", limit=3)
        budget.increment_session_external_count_atomic("t1", "s1", limit=3)
        assert budget.get_session_external_count("t1", "s1") == 2
        assert budget.get_session_external_count("t1", "s2") == 0


# =============================================================
# Per-tenant monthly counter
# =============================================================


class TestMonthlyCounter:
    def test_initial_monthly_count_is_zero(self, budget):
        assert budget.get_tenant_monthly_budget("t1") == 0

    def test_atomic_monthly_increment(self, budget):
        new_val = budget.increment_tenant_monthly_budget_atomic(
            "t1", limit=5
        )
        assert new_val == 1

    def test_monthly_cap_enforced(self, budget):
        for expected in (1, 2, 3):
            got = budget.increment_tenant_monthly_budget_atomic(
                "t1", limit=3
            )
            assert got == expected
        with pytest.raises(BudgetExhaustedError) as exc_info:
            budget.increment_tenant_monthly_budget_atomic(
                "t1", limit=3
            )
        assert exc_info.value.scope == "tenant_monthly"

    def test_month_boundary_independent_partitions(self, budget):
        """Two different YYYY-MM tags are independent budgets — no
        cron reset required."""
        budget.increment_tenant_monthly_budget_atomic(
            "t1", limit=5, month_tag="2026-04"
        )
        budget.increment_tenant_monthly_budget_atomic(
            "t1", limit=5, month_tag="2026-04"
        )
        assert budget.get_tenant_monthly_budget("t1", "2026-04") == 2
        assert budget.get_tenant_monthly_budget("t1", "2026-05") == 0

    def test_tenant_isolation(self, budget, dynamodb):
        budget.increment_tenant_monthly_budget_atomic("t1", limit=5)
        budget.increment_tenant_monthly_budget_atomic("t1", limit=5)
        assert budget.get_tenant_monthly_budget("t1") == 2
        assert budget.get_tenant_monthly_budget("t2") == 0

    def test_month_tag_is_utc_yyyy_mm(self, budget):
        tag = ExternalBudgetStore._month_tag()
        assert len(tag) == 7
        assert tag[4] == "-"
        year, month = tag.split("-")
        assert 2020 <= int(year) <= 2100
        assert 1 <= int(month) <= 12
