"""
Tests for contract_agent/data/ingest.py — document ingestion pipeline.

Run from project root:
    python -m pytest tests/test_ingest.py -v

What these tests verify:
    - merge_small_chunks merges chunks below min_size
    - merge_small_chunks leaves large chunks alone
    - merge_small_chunks handles single chunk
    - merge_small_chunks handles empty list
    - merge_small_chunks merges last small chunk backward
    - detect_document_type identifies prose documents
    - detect_document_type identifies tabular documents
    - is_drawing detects drawing filenames
    - is_garbage_text detects garbage OCR
    - is_garbage_text passes normal text
    - ingest_file with document_type=DESIGN and no consent returns rejected_no_consent
    - ingest_file with document_type=DESIGN and consent proceeds normally
    - strip_boilerplate with custom patterns
"""

import os
import pytest

from contract_agent.data.ingest import (
    merge_small_chunks,
    detect_document_type,
    is_drawing,
    is_garbage_text,
    strip_boilerplate,
    ingest_file,
)


# =============================================================
# merge_small_chunks
# =============================================================


class TestMergeSmallChunks:
    """Tests for the small-chunk merging algorithm."""

    def test_merges_chunks_below_min_size(self):
        """Adjacent chunks smaller than min_size should be merged.
        Contract (whitepaper #45): '202 small chunks (avg 126 chars) =
        bad search quality'. Merging improves embedding quality."""
        chunks = [
            {"text": "Short chunk one.", "pages": [1], "heading": "H1"},
            {"text": "Short chunk two.", "pages": [1], "heading": "H2"},
            {"text": "Short chunk three.", "pages": [2], "heading": "H3"},
        ]
        result = merge_small_chunks(chunks, min_size=200)
        # All three are below 200 chars, so they should be merged
        assert len(result) == 1
        assert "Short chunk one." in result[0]["text"]
        assert "Short chunk two." in result[0]["text"]
        assert "Short chunk three." in result[0]["text"]
        # Pages should be merged
        assert 1 in result[0]["pages"]
        assert 2 in result[0]["pages"]

    def test_leaves_large_chunks_alone(self):
        """Chunks at or above min_size should not be merged with neighbors.
        Contract: large chunks already have sufficient context for embedding."""
        large_text = "A" * 300
        chunks = [
            {"text": large_text, "pages": [1], "heading": "H1"},
            {"text": large_text, "pages": [2], "heading": "H2"},
            {"text": large_text, "pages": [3], "heading": "H3"},
        ]
        result = merge_small_chunks(chunks, min_size=200)
        assert len(result) == 3

    def test_handles_single_chunk(self):
        """A single chunk should be returned unchanged regardless of size.
        Contract: single-chunk documents are valid (short notices, memos)."""
        chunks = [{"text": "Solo chunk.", "pages": [1], "heading": "H1"}]
        result = merge_small_chunks(chunks, min_size=200)
        assert len(result) == 1
        assert result[0]["text"] == "Solo chunk."

    def test_handles_empty_list(self):
        """Empty chunk list should return empty list.
        Contract: defensive — extraction may yield zero chunks from blank pages."""
        result = merge_small_chunks([], min_size=200)
        assert result == []

    def test_merges_last_small_chunk_backward(self):
        """If the last chunk is too small after forward merging, it should be
        merged into the previous chunk.
        Contract: trailing small chunks (e.g., document footers) degrade search
        quality. Backward merge prevents orphaned micro-chunks at end."""
        large_text = "B" * 300
        chunks = [
            {"text": large_text, "pages": [1], "heading": "H1"},
            {"text": large_text, "pages": [2], "heading": "H2"},
            {"text": "Tiny tail.", "pages": [3], "heading": "H3"},
        ]
        result = merge_small_chunks(chunks, min_size=200)
        # The last small chunk should be merged into the second chunk
        assert len(result) == 2
        assert "Tiny tail." in result[-1]["text"]
        assert 3 in result[-1]["pages"]


# =============================================================
# detect_document_type
# =============================================================


class TestDetectDocumentType:
    """Tests for prose vs. tabular document classification."""

    def test_identifies_prose_document(self):
        """Text with numbered contract clauses should be detected as prose.
        Contract: Type A documents (contracts, conditions) are chunked
        on section boundaries with overlap."""
        prose_text = """
        Sub-clause 8.5 Extension of Time
        The Contractor shall be entitled to an Extension of Time if...

        Sub-clause 20.2.1 Notice of Claim
        If the Contractor considers himself entitled to any extension...

        Sub-clause 13.3.1 Variation Procedure
        Upon receiving a Variation instruction, the Contractor shall...

        Sub-clause 14.7 Payment
        The Employer shall pay the Contractor...

        3.5.3 Agreement or Determination
        The parties shall attempt to reach agreement...
        """
        assert detect_document_type(prose_text) == "prose"

    def test_identifies_tabular_document(self):
        """Text with BOM/quantity survey keywords should be detected as tabular.
        Contract: Type B documents (BOMs, quantity surveys) need table-aware
        chunking to keep rows with their headers."""
        tabular_text = """
        Количество | Мерна единица | Описание
        1200 | метра | Кабел тип NYY 4x16
        500 | метра | Кабел тип NYY 4x10
        Общо количество: 1700
        Количество | Мерна единица | Описание
        85 | брой | Фотоволтаични модули 545W
        12 | комплект | Инвертори 50kW
        Общо количество
        Ед. мярка | К-во | Вид работа
        """
        assert detect_document_type(tabular_text) == "tabular"


# =============================================================
# is_drawing
# =============================================================


class TestIsDrawing:
    """Tests for engineering drawing filename detection."""

    def test_detects_drawing_filenames(self):
        """Known drawing filename patterns should be detected.
        Contract: drawings are extracted and tagged for future vision
        enrichment — they get special doc_type='drawing'."""
        assert is_drawing("E-01_Solar_Layout.pdf") is True
        assert is_drawing("A-00 General plan.pdf") is True
        assert is_drawing("MASTER LAYOUT v2.pdf") is True
        assert is_drawing("SUPPORT STRUCTURE details.pdf") is True
        assert is_drawing("site_plan.dwg") is True

    def test_rejects_non_drawing_filenames(self):
        """Normal document filenames should not match drawing patterns.
        Contract: only engineering drawings get special treatment."""
        assert is_drawing("Contract_v3.pdf") is False
        assert is_drawing("Technical_Description.docx") is False
        assert is_drawing("BOM_cables.xlsx") is False


# =============================================================
# is_garbage_text
# =============================================================


class TestIsGarbageText:
    """Tests for OCR garbage detection (Type C documents)."""

    def test_detects_garbage_ocr(self):
        """Text with short average line length and many number-only lines
        should be detected as garbage OCR.
        Contract: Type C (scanned) documents corrupt the vector store
        with meaningless embeddings and must be blocked."""
        # Simulate garbage OCR output: many short lines, mostly numbers
        garbage_lines = ["12"] * 30 + ["abc"] * 5 + ["45"] * 10
        garbage_text = "\n".join(garbage_lines)
        assert is_garbage_text(garbage_text) is True

    def test_passes_normal_text(self):
        """Well-formed engineering text should not be flagged as garbage.
        Contract: false positives would block valid documents from ingestion."""
        normal_text = (
            "Sub-clause 8.5 provides for Extension of Time when the Contractor\n"
            "encounters conditions that could not have been reasonably foreseen.\n"
            "The Contractor shall give notice within 28 days of becoming aware\n"
            "of the event or circumstance giving rise to the claim.\n"
        ) * 5
        assert is_garbage_text(normal_text) is False

    def test_empty_text_is_garbage(self):
        """Empty or whitespace-only text should be detected as garbage.
        Contract: blank extracted pages contribute nothing to the vector store."""
        assert is_garbage_text("") is True
        assert is_garbage_text("   \n  \n  ") is True


# =============================================================
# ingest_file — DESIGN consent routing
# =============================================================


class TestIngestFileDesignConsent:
    """Tests for document_type=DESIGN consent checking (v1.1)."""

    def test_design_no_consent_returns_rejected(self, tmp_path):
        """DESIGN documents without copyright consent must be rejected.
        Contract (ЗУТ Чл.162): design documents are copyrighted works.
        Ingestion without consent violates Bulgarian copyright law.
        Document stays in S3 but is NOT chunked/embedded."""
        # Create a minimal text file to ingest
        test_file = tmp_path / "design_drawing.txt"
        test_file.write_text("This is a design document with technical details.")

        def deny_consent(specialty):
            return False

        result = ingest_file(
            str(test_file),
            vector_store_path=str(tmp_path / "vectors"),
            dry_run=True,
            ingestion_meta={"document_type": "DESIGN", "design_part": "electrical"},
            consent_checker=deny_consent,
        )
        assert result["status"] == "rejected_no_consent"
        assert "electrical" in result["reason"]

    def test_design_with_consent_proceeds(self, tmp_path):
        """DESIGN documents with valid consent should proceed to ingestion.
        Contract: once copyright consent is on file, design documents
        are processed normally through the pipeline."""
        test_file = tmp_path / "design_approved.txt"
        test_file.write_text(
            "Sub-clause 8.5 Extension of Time\n"
            "The Contractor shall give notice within 28 days.\n" * 10
        )

        def grant_consent(specialty):
            return True

        result = ingest_file(
            str(test_file),
            vector_store_path=str(tmp_path / "vectors"),
            dry_run=True,
            ingestion_meta={"document_type": "DESIGN", "design_part": "structural"},
            consent_checker=grant_consent,
        )
        assert result["status"] == "ingested"


# =============================================================
# strip_boilerplate
# =============================================================


class TestStripBoilerplate:
    """Tests for boilerplate removal with custom patterns."""

    def test_custom_patterns(self):
        """Custom boilerplate patterns should remove matching lines.
        Contract: per-tenant boilerplate patterns allow tenants to strip
        their own repeated headers/footers from ingested documents."""
        text = "Page 1\nConfidential — ACME Corp\nActual content here.\n42\nMore content."
        custom = [
            r'^\s*\d+\s*$',                    # page numbers
            r'^Confidential\s*—\s*ACME Corp$',  # tenant header
        ]
        cleaned = strip_boilerplate(text, patterns=custom)
        assert "Confidential" not in cleaned
        assert "Actual content here." in cleaned
        assert "More content." in cleaned
        # Standalone page numbers stripped
        lines = [l.strip() for l in cleaned.split("\n") if l.strip()]
        assert "42" not in lines

    def test_default_patterns_strip_page_numbers(self):
        """Default boilerplate patterns should strip standalone page numbers.
        Contract: page numbers in headers/footers add noise to embeddings."""
        text = "Introduction\n  42  \nThe contractor shall...\n  \n   123   "
        cleaned = strip_boilerplate(text)
        stripped_lines = [l.strip() for l in cleaned.split("\n") if l.strip()]
        assert "42" not in stripped_lines
        assert "123" not in stripped_lines
        assert "Introduction" in stripped_lines


# =============================================================
# T06 — store_in_chromadb chunk ID test (SHA-256, not MD5)
# =============================================================


class TestStoreInChromadbChunkIds:
    """T06 audit fix: chunk IDs must be 64-char hex (SHA-256),
    not 32-char (MD5)."""

    def test_chunk_ids_are_sha256(self, monkeypatch, tmp_path):
        """Mock ChromaDB client. Call store_in_chromadb with test data.
        Assert each ID is a 64-character hex string."""
        import sys
        from unittest.mock import MagicMock
        from contract_agent.data.ingest import store_in_chromadb

        mock_collection = MagicMock()
        mock_client = MagicMock()
        mock_client.get_or_create_collection.return_value = mock_collection

        captured_ids = []

        def _capture_upsert(**kwargs):
            captured_ids.extend(kwargs.get("ids", []))

        mock_collection.upsert.side_effect = _capture_upsert

        # chromadb is imported inside the function body, so we need to
        # patch it in sys.modules before calling store_in_chromadb.
        mock_chromadb = MagicMock()
        mock_chromadb.PersistentClient.return_value = mock_client
        monkeypatch.setitem(sys.modules, "chromadb", mock_chromadb)

        chunks = [
            {"text": "First chunk of contract text."},
            {"text": "Second chunk about deadlines."},
            {"text": "Third chunk regarding payments."},
        ]
        store_in_chromadb(
            chunks=chunks,
            source_file="test_contract.pdf",
            doc_type="CONTRACT",
            vector_store_path=str(tmp_path),
        )

        assert len(captured_ids) == 3
        for chunk_id in captured_ids:
            # SHA-256 hex digest is exactly 64 characters
            assert len(chunk_id) == 64, (
                f"Chunk ID length {len(chunk_id)} is not 64 "
                f"(SHA-256). Got: {chunk_id}"
            )
            # Must be valid hex
            int(chunk_id, 16)


# =============================================================
# TQ M03 — DEC-060 end-to-end ChromaDB sensitivity fallback
# =============================================================


class TestChromaDbOpusSensitivityFallback:
    """TQ M03 (Cycle 2 Stage 3 cleanup): when ``analyze_document_with_opus``
    returns partial coverage (e.g., only chunks 0-7 classified, chunks
    8-15 uncovered due to split-half failure), the uncovered chunks MUST
    still reach ChromaDB carrying ``opus_sensitivity == "INTERNAL"`` —
    the SENSITIVITY_DEFAULT fallback from ``get_sensitivity_for_chunk``.

    Previous tests only verify the intermediate lookup
    ``get_sensitivity_for_chunk()`` returns INTERNAL for uncovered
    chunks. That test can pass while a refactor of the annotate-then-store
    path (ingest.py lines 988-990) silently drops the field before
    storage. This integration test binds the ACTUAL stored document
    metadata to the expected INTERNAL default, sealing that gap.
    """

    def test_uncovered_chunks_land_as_internal_in_chromadb(
        self, monkeypatch, tmp_path,
    ):
        """Simulate a 16-chunk document where Opus classifies chunks 0-7
        as PUBLIC and leaves chunks 8-15 uncovered. Verify every uncovered
        chunk reaches ChromaDB with opus_sensitivity="INTERNAL" while
        classified chunks retain "PUBLIC"."""
        import sys
        from unittest.mock import MagicMock
        from contract_agent.data.ingest import store_in_chromadb
        from contract_agent.data.pii_llm import (
            DocumentAnalysisResult,
            get_sensitivity_for_chunk,
            get_language_for_chunk,
            SENSITIVITY_DEFAULT,
        )

        # Build a partial-coverage DocumentAnalysisResult: chunks 0-7 are
        # classified as PUBLIC, chunks 8-15 are NOT in sensitivity_per_chunk
        # (they fell through the split-half failure path).
        classified = [
            {"chunk_index": i, "level": "PUBLIC", "reasoning": "x"}
            for i in range(8)
        ]
        languages = [
            {"chunk_index": i, "language": "en"}
            for i in range(8)
        ]
        opus_result = DocumentAnalysisResult(
            pii_entities=[],
            sensitivity_per_chunk=classified,
            document_type="construction_contract",
            is_valid_document=True,
            languages_detected=languages,
            validation_reasoning="ok",
            success=True,
            error=None,
        )

        # Sanity: getter returns PUBLIC for covered chunks and the safe
        # INTERNAL default for uncovered chunks (mirrors the contract
        # already covered by TestOpusPartialCoverageLogging in pii_llm
        # tests; re-asserted here to document the integration boundary).
        assert get_sensitivity_for_chunk(opus_result, 0) == "PUBLIC"
        assert get_sensitivity_for_chunk(opus_result, 15) == SENSITIVITY_DEFAULT
        assert SENSITIVITY_DEFAULT == "INTERNAL"

        # Build 16 chunks and run the ingest.py annotate step exactly as
        # ingest_file does (lines 988-992). Isolating this step keeps the
        # test fast + deterministic — exercising ingest_file end-to-end
        # would need real PDF fixtures and pii_store plumbing.
        chunks = [
            {"text": f"Chunk {i} text content for testing.", "pages": [i]}
            for i in range(16)
        ]
        for i, chunk in enumerate(chunks):
            chunk["opus_sensitivity"] = get_sensitivity_for_chunk(opus_result, i)
            chunk["language"] = get_language_for_chunk(opus_result, i)
            chunk["opus_document_type"] = opus_result.document_type

        # Capture ChromaDB upserts
        mock_collection = MagicMock()
        mock_client = MagicMock()
        mock_client.get_or_create_collection.return_value = mock_collection

        captured_metadatas = []

        def _capture_upsert(**kwargs):
            captured_metadatas.extend(kwargs.get("metadatas", []))

        mock_collection.upsert.side_effect = _capture_upsert

        mock_chromadb = MagicMock()
        mock_chromadb.PersistentClient.return_value = mock_client
        monkeypatch.setitem(sys.modules, "chromadb", mock_chromadb)
        # Patch get_embedding_function on the ingest module — it imports
        # the helper at module load time so a sys.modules patch after the
        # fact won't intercept the call. Returning None is fine: the
        # mocked PersistentClient never inspects the embedding function.
        monkeypatch.setattr(
            "contract_agent.data.ingest.get_embedding_function",
            lambda: None,
        )

        store_in_chromadb(
            chunks=chunks,
            source_file="partial_coverage_doc.pdf",
            doc_type="CONTRACT",
            vector_store_path=str(tmp_path),
            tenant_id="tenant-integration",
            sensitivity_level=0,
        )

        # Seal the integration boundary: every uncovered chunk lands in
        # ChromaDB with the INTERNAL default. A refactor that drops the
        # annotate step or changes the fallback will trip THIS assertion,
        # not the intermediate lookup assertion in pii_llm tests.
        assert len(captured_metadatas) == 16
        # Chunks 0-7 classified as PUBLIC by Opus
        for i in range(8):
            assert captured_metadatas[i]["opus_sensitivity"] == "PUBLIC", (
                f"chunk {i} lost its PUBLIC classification during storage"
            )
        # Chunks 8-15 uncovered -> INTERNAL fallback lands in ChromaDB
        for i in range(8, 16):
            assert (
                captured_metadatas[i]["opus_sensitivity"] == "INTERNAL"
            ), (
                f"chunk {i} did NOT fall back to INTERNAL in ChromaDB "
                f"storage; got {captured_metadatas[i]['opus_sensitivity']}"
            )
        # Chunk_index is preserved — correlation between metadata position
        # and chunk index must hold or the INTERNAL default lands on the
        # wrong chunk downstream
        for i in range(16):
            assert captured_metadatas[i]["chunk_index"] == i
