# ============================================================
# Governium — Test Configuration
#
# This file is loaded by pytest automatically.
# Backend workstream will add fixtures here as tests are written.
#
# WHY tests matter (from white paper Section 6.4):
# "Every behavioral decision must have a corresponding test.
# Tests are the only form of memory that actively fights back
# when a new Claude session tries to contradict a previous
# decision."
# ============================================================

import pytest


@pytest.fixture(autouse=True)
def _reset_dynamo_store_singleton():
    """Reset the DynamoStore singleton between every test.

    The singleton pattern (P1-1 fix) caches the DynamoStore at module
    level for Lambda container reuse. In tests, a cached instance from
    a moto-backed test would leak into the next test and cause
    cross-test contamination. Resetting after every test ensures each
    test starts with a clean slate.
    """
    yield
    from contract_agent.state.dynamo_store import _reset_dynamo_store_singleton as reset
    reset()
