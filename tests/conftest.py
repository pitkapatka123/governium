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
def _reset_store_singletons():
    """Reset the DynamoStore and DynamoPiiStore singletons between every test.

    The singleton pattern caches the store at module level for Lambda
    container reuse. In tests, a cached instance from a moto-backed
    test would leak into the next test and cause cross-test
    contamination. Resetting after every test ensures each test starts
    with a clean slate.
    """
    yield
    from contract_agent.state.dynamo_store import _reset_dynamo_store_singleton as reset_dynamo
    from contract_agent.data.pii import _reset_pii_store_singleton as reset_pii
    from contract_agent.upload_lock import _reset_upload_lock_singleton as reset_lock
    reset_dynamo()
    reset_pii()
    reset_lock()


@pytest.fixture(autouse=True)
def _reset_spacy_cache_global():
    """Clear the pii._MODEL_CACHE LRU and per-language loading locks
    between EVERY test (Cycle 1 T08 — hoisted from a class-scoped
    autouse inside TestLoadSpacyModelEfs).

    Why module-level autouse rather than keeping it scoped:
      - Other test classes (TestBulgarianDualPath, TestRouterTranslationPiiOrder)
        patch pii._load_spacy_model directly with MagicMock-style
        fakes. Today those tests don't touch the cache, but a future
        refactor that removes the patch or calls the real loader
        could pick up a stale Language object cached by an earlier
        test and either crash (because spaCy is not installed in CI)
        or silently succeed against the WRONG model.
      - Cleanup is trivial: clearing an OrderedDict and a dict of
        locks is O(k) for k ≤ 5. Negligible per-test overhead.
      - Defensive: protects the LRU-semantics tests in
        TestLoadSpacyModelEfs even if their class-level autouse is
        ever accidentally removed or shadowed.

    No clash with other autouses — this fixture only touches
    pii._MODEL_CACHE and pii._LOADING_LOCKS, both of which are
    independent of the DynamoStore / DynamoPiiStore state cleared
    by _reset_store_singletons."""
    from contract_agent.data.pii import _reset_spacy_cache
    _reset_spacy_cache()
    yield
    _reset_spacy_cache()
