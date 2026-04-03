"""
Tests for fidic_agent/data/contract.py — RAG-backed contract data source.

Run from project root:
    python -m pytest tests/test_contract.py -v

What these tests verify:
    - ContractSource with no vector store falls back to hardcoded
    - ContractSource search returns results sorted by distance
    - ContractSource._distance_to_confidence thresholds correct
    - ContractSource._build_where_filter returns None when no filters
    - ContractSource._build_where_filter returns book_type filter
    - ContractSource with tenant_id uses tenant-scoped collection names
    - ContractSource get_deadline delegates to hardcoded fallback
    - ContractSource get_chain delegates to hardcoded fallback
"""

import json
import os

import pytest

from fidic_agent.data.contract import ContractSource
from fidic_agent.data.hardcoded import HardcodedSource


# =============================================================
# Fixtures
# =============================================================


@pytest.fixture
def empty_vector_path(tmp_path):
    """A temporary directory with no ChromaDB data."""
    vdir = tmp_path / "empty_vectors"
    vdir.mkdir()
    return str(vdir)


@pytest.fixture
def populated_vector_path(tmp_path, monkeypatch):
    """A temporary ChromaDB store with a small test collection.
    Contains 4 chunks simulating FIDIC contract clauses.
    Monkeypatches get_embedding_function so ContractSource uses
    ChromaDB's default embedding (matching fixture creation)."""
    import chromadb

    # Patch so ContractSource.__init__ uses the same default embeddings
    monkeypatch.setattr("fidic_agent.data.contract.get_embedding_function", lambda: None)

    vdir = tmp_path / "populated_vectors"
    vdir.mkdir()

    client = chromadb.PersistentClient(path=str(vdir))
    collection = client.get_or_create_collection(
        name="fidic_documents",
        metadata={"description": "Test FIDIC documents"},
    )

    # Insert 4 test chunks with known content
    collection.add(
        ids=["chunk_1", "chunk_2", "chunk_3", "chunk_4"],
        documents=[
            "Sub-clause 8.5 Extension of Time for Completion. "
            "The Contractor shall be entitled to Extension of Time if delayed by Employer causes.",
            "Sub-clause 20.2.1 Notice of Claim. "
            "The Contractor shall give notice within 28 days of becoming aware of the event.",
            "Sub-clause 18.2 Exceptional Events. "
            "If an Exceptional Event occurs, the affected party shall give notice within 14 days.",
            "Sub-clause 14.7 Payment. "
            "The Employer shall pay to the Contractor the amount certified by the Engineer.",
        ],
        metadatas=[
            {"source": "silver_book.pdf", "heading": "8.5 Extension of Time",
             "doc_type": "prose", "pages": "[1,2]", "book_type": "silver",
             "document_type": "CONTRACT", "sensitivity_level": 0},
            {"source": "silver_book.pdf", "heading": "20.2.1 Notice of Claim",
             "doc_type": "prose", "pages": "[5]", "book_type": "silver",
             "document_type": "CONTRACT", "sensitivity_level": 0},
            {"source": "silver_book.pdf", "heading": "18.2 Exceptional Events",
             "doc_type": "prose", "pages": "[8]", "book_type": "silver",
             "document_type": "CONTRACT", "sensitivity_level": 0},
            {"source": "red_book.pdf", "heading": "14.7 Payment",
             "doc_type": "prose", "pages": "[12]", "book_type": "red",
             "document_type": "CONTRACT", "sensitivity_level": 0},
        ],
    )

    return str(vdir)


@pytest.fixture
def tenant_vector_path(tmp_path, monkeypatch):
    """A temporary ChromaDB store with tenant-scoped collections.
    Monkeypatches get_embedding_function so ContractSource uses
    ChromaDB's default embedding (matching fixture creation)."""
    import chromadb

    # Patch so ContractSource.__init__ uses the same default embeddings
    monkeypatch.setattr("fidic_agent.data.contract.get_embedding_function", lambda: None)

    vdir = tmp_path / "tenant_vectors"
    vdir.mkdir()

    client = chromadb.PersistentClient(path=str(vdir))

    # Create tenant_acme_level_0 collection
    col = client.get_or_create_collection(
        name="tenant_acme_level_0",
        metadata={"description": "ACME tenant level 0"},
    )
    col.add(
        ids=["t_chunk_1"],
        documents=["Sub-clause 8.5 Extension of Time."],
        metadatas=[{"source": "contract.pdf", "heading": "8.5", "doc_type": "prose",
                    "pages": "[1]", "book_type": "silver", "document_type": "CONTRACT",
                    "sensitivity_level": 0}],
    )

    # Create tenant_acme_level_1 collection
    col1 = client.get_or_create_collection(
        name="tenant_acme_level_1",
        metadata={"description": "ACME tenant level 1"},
    )
    col1.add(
        ids=["t_chunk_2"],
        documents=["Confidential: cost estimate for variation order."],
        metadatas=[{"source": "cost_est.pdf", "heading": "Cost", "doc_type": "tabular",
                    "pages": "[1]", "book_type": "silver", "document_type": "COST",
                    "sensitivity_level": 1}],
    )

    return str(vdir)


# =============================================================
# Fallback to HardcodedSource
# =============================================================


class TestFallbackBehavior:
    """Tests for fallback when no vector store is available."""

    def test_no_vector_store_falls_back_to_hardcoded(self, tmp_path):
        """ContractSource with a nonexistent vector_store_path should fall
        back to HardcodedSource for all operations.
        Contract: local dev without ingested documents must still work.
        The hardcoded FIDIC deadlines and chains are the Phase 1 baseline."""
        nonexistent = str(tmp_path / "does_not_exist")
        source = ContractSource(vector_store_path=nonexistent)
        # No collections loaded — falls back
        assert source.collections == []
        # search delegates to HardcodedSource.search() which returns []
        results = source.search("extension of time", top_k=3)
        assert isinstance(results, list)
        # get_deadline still works via fallback
        deadline = source.get_deadline("8.5")
        assert deadline is not None
        assert deadline["days"] == 28

    def test_empty_vector_store_falls_back(self, empty_vector_path, monkeypatch):
        """ContractSource with an empty ChromaDB directory should fall
        back to HardcodedSource.
        Contract: newly provisioned tenant has no documents yet."""
        # Patch to avoid loading sentence-transformer for an empty store
        monkeypatch.setattr("fidic_agent.data.contract.get_embedding_function", lambda: None)
        source = ContractSource(vector_store_path=empty_vector_path)
        assert source.collections == []
        # search delegates to HardcodedSource.search() which returns []
        results = source.search("claim notice", top_k=3)
        assert isinstance(results, list)


# =============================================================
# Search with populated store
# =============================================================


class TestSearchPopulated:
    """Tests for search over populated ChromaDB collections."""

    def test_search_returns_sorted_by_distance(self, populated_vector_path):
        """Search results must be sorted by distance (best match first).
        Contract: the agent presents the most relevant chunks to the model.
        Distance-sorted results ensure the best matches are at the top."""
        source = ContractSource(vector_store_path=populated_vector_path)
        results = source.search("extension of time delay", top_k=4)
        assert len(results) > 0
        # Verify sorted by distance
        distances = [r["distance"] for r in results if r.get("distance") is not None]
        assert distances == sorted(distances)

    def test_search_includes_metadata(self, populated_vector_path):
        """Search results must include source metadata fields.
        Contract: the agent needs source, heading, and confidence for
        citation and presentation to the engineer."""
        source = ContractSource(vector_store_path=populated_vector_path)
        results = source.search("payment certification", top_k=2)
        assert len(results) > 0
        first = results[0]
        assert "source" in first
        assert "heading" in first
        assert "confidence" in first
        assert "distance" in first


# =============================================================
# _distance_to_confidence
# =============================================================


class TestDistanceToConfidence:
    """Tests for distance-to-confidence label conversion."""

    def test_high_confidence_below_040(self):
        """Distance < 0.40 should map to HIGH confidence.
        Contract: direct match — trust it. The threshold was validated
        against test data during Phase 2 development."""
        assert ContractSource._distance_to_confidence(0.10) == "HIGH"
        assert ContractSource._distance_to_confidence(0.39) == "HIGH"

    def test_medium_confidence_040_060(self):
        """Distance 0.40-0.60 should map to MEDIUM confidence.
        Contract: related content — use with caveat."""
        assert ContractSource._distance_to_confidence(0.40) == "MEDIUM"
        assert ContractSource._distance_to_confidence(0.59) == "MEDIUM"

    def test_low_confidence_060_080(self):
        """Distance 0.60-0.80 should map to LOW confidence.
        Contract: weak match — warn the engineer."""
        assert ContractSource._distance_to_confidence(0.60) == "LOW"
        assert ContractSource._distance_to_confidence(0.79) == "LOW"

    def test_none_confidence_above_080(self):
        """Distance > 0.80 should map to NONE.
        Contract: irrelevant content — say so explicitly."""
        assert ContractSource._distance_to_confidence(0.80) == "NONE"
        assert ContractSource._distance_to_confidence(1.50) == "NONE"

    def test_none_distance_returns_none(self):
        """None distance should map to NONE confidence.
        Contract: missing distance metadata is treated as irrelevant."""
        assert ContractSource._distance_to_confidence(None) == "NONE"


# =============================================================
# _build_where_filter
# =============================================================


class TestBuildWhereFilter:
    """Tests for ChromaDB metadata filter construction."""

    def test_no_filters_returns_none(self, tmp_path):
        """No active filters should produce None (no where clause).
        Contract: when no filters are set, all chunks are eligible."""
        nonexistent = str(tmp_path / "nope")
        source = ContractSource(vector_store_path=nonexistent)
        assert source._build_where_filter() is None

    def test_book_type_filter(self, tmp_path):
        """book_type_filter should produce a where clause with book_type.
        Contract (ADR #12): book_type filtering allows queries scoped to
        a specific FIDIC book edition (red, yellow, silver, etc.)."""
        nonexistent = str(tmp_path / "nope")
        source = ContractSource(
            vector_store_path=nonexistent,
            book_type_filter="silver",
        )
        where = source._build_where_filter()
        assert where is not None
        assert where == {"book_type": "silver"}


# =============================================================
# Tenant-scoped collections
# =============================================================


class TestTenantScoping:
    """Tests for multi-tenant collection naming and isolation."""

    def test_tenant_id_uses_scoped_collections(self, tenant_vector_path):
        """ContractSource with tenant_id should load tenant_{id}_level_{n}
        collections instead of the legacy 'fidic_documents'.
        Contract (ADR #12): tenant isolation — each tenant's documents
        live in separate collections."""
        source = ContractSource(
            vector_store_path=tenant_vector_path,
            tenant_id="acme",
            allowed_levels=[0, 1],
        )
        assert source.tenant_id == "acme"
        # Should have loaded 2 collections (level 0 and level 1)
        assert len(source.collections) == 2

    def test_tenant_search_returns_cross_level_results(self, tenant_vector_path):
        """Search across tenant collections should merge results from
        all allowed levels.
        Contract: a user with access to levels [0, 1] should see results
        from both public and internal documents."""
        source = ContractSource(
            vector_store_path=tenant_vector_path,
            tenant_id="acme",
            allowed_levels=[0, 1],
        )
        results = source.search("extension of time", top_k=5)
        assert len(results) > 0


# =============================================================
# Delegation to HardcodedSource
# =============================================================


class TestDelegation:
    """Tests for get_deadline and get_chain delegation."""

    def test_get_deadline_delegates_to_hardcoded(self, tmp_path):
        """get_deadline should delegate to HardcodedSource.
        Contract: Phase 1 hardcoded deadlines are authoritative.
        Phase 5 will implement contract-backed extraction."""
        nonexistent = str(tmp_path / "nope")
        source = ContractSource(vector_store_path=nonexistent)
        deadline = source.get_deadline("8.5")
        expected = HardcodedSource().get_deadline("8.5")
        assert deadline == expected
        assert deadline["days"] == 28

    def test_get_chain_delegates_to_hardcoded(self, tmp_path):
        """get_chain should delegate to HardcodedSource.
        Contract: procedural chains are hardcoded Phase 1 data.
        Contract text is attached for reference, but the chain
        structure comes from the authoritative hardcoded source."""
        nonexistent = str(tmp_path / "nope")
        source = ContractSource(vector_store_path=nonexistent)
        chain = source.get_chain("exceptional_event")
        expected = HardcodedSource().get_chain("exceptional_event")
        assert chain == expected
        assert "18.2" in chain["triggers"]
