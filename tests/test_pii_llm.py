"""
Tests for contract_agent/data/pii_llm.py — DEC-060 Opus document intelligence.

Run from project root:
    python -m pytest tests/test_pii_llm.py -v

What these tests verify:
    1. Happy path: valid structured JSON parsed into DocumentAnalysisResult
    2. Opus timeout: success=False, safe defaults returned
    3. Malformed JSON: graceful degradation, success=False
    4. PII merge: Opus + regex detections merged without duplicates
    5. Sensitivity metadata: classifications written to chunk metadata
    6. Document validation: invalid docs logged but NOT rejected
    7. Model routing: resolve_main_model() (Opus) used, NOT resolve_classifier_model()
    8. Edge cases: empty chunks, single chunk, large documents
    9. Markdown fence stripping: ```json ... ``` wrapping handled
   10. Integration: ingest_file calls Opus and writes metadata to chunks
"""

import json
import pytest
from unittest.mock import patch, MagicMock, call

from contract_agent.data.pii_llm import (
    DocumentAnalysisResult,
    analyze_document_with_opus,
    merge_pii_detections,
    get_sensitivity_for_chunk,
    get_language_for_chunk,
    _parse_response,
    _build_user_message,
    SENSITIVITY_DEFAULT,
    VALID_SENSITIVITY_LEVELS,
)


# ---- Test fixtures ----

def _sample_chunks(n=3):
    """Build N sample chunks with text content."""
    return [
        {"text": f"This is chunk {i} with some contract text about construction.", "pages": [i + 1]}
        for i in range(n)
    ]


def _valid_opus_response_json(num_chunks=3):
    """Build a valid Opus response JSON dict."""
    return {
        "pii_entities": [
            {"text": "John Smith", "label": "PERSON", "chunk_index": 0, "start": 10, "end": 20},
            {"text": "+359 888 123 456", "label": "PHONE", "chunk_index": 1, "start": 5, "end": 21},
            {"text": "123 Main Street, Sofia", "label": "ADDRESS", "chunk_index": 2, "start": 0, "end": 22},
        ],
        "sensitivity_per_chunk": [
            {"chunk_index": 0, "level": "CONFIDENTIAL", "reasoning": "Contains named party"},
            {"chunk_index": 1, "level": "RESTRICTED", "reasoning": "Contains phone number"},
            {"chunk_index": 2, "level": "PUBLIC", "reasoning": "Generic address reference"},
        ],
        "document_type": "construction_contract",
        "is_valid_document": True,
        "languages_detected": [
            {"chunk_index": 0, "language": "en"},
            {"chunk_index": 1, "language": "bg"},
            {"chunk_index": 2, "language": "en"},
        ],
        "validation_reasoning": "Document contains numbered clauses consistent with a construction contract.",
    }


def _mock_invoke_response(json_data):
    """Build an Anthropic-format response dict from a JSON payload."""
    return {
        "id": "msg_test_123",
        "type": "message",
        "role": "assistant",
        "model": "eu.anthropic.claude-opus-4-6-v1",
        "content": [
            {"type": "text", "text": json.dumps(json_data)},
        ],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 5000, "output_tokens": 500},
    }


# =============================================================
# 1. Happy path — valid structured JSON
# =============================================================


class TestHappyPath:
    """Verify all 4 tasks are parsed correctly from valid Opus response."""

    @patch("contract_agent.data.pii_llm.llm_client")
    def test_all_four_tasks_parsed(self, mock_llm):
        """Valid JSON response produces a complete DocumentAnalysisResult."""
        response_data = _valid_opus_response_json()
        mock_llm.resolve_main_model.return_value = "eu.anthropic.claude-opus-4-6-v1"
        mock_llm.invoke.return_value = _mock_invoke_response(response_data)

        chunks = _sample_chunks(3)
        result = analyze_document_with_opus(chunks, "contract.pdf", "tenant_abc")

        assert result.success is True
        assert result.error is None
        assert len(result.pii_entities) == 3
        assert result.pii_entities[0]["text"] == "John Smith"
        assert result.pii_entities[0]["label"] == "PERSON"
        assert result.pii_entities[0]["source"] == "opus"

        assert len(result.sensitivity_per_chunk) == 3
        assert result.sensitivity_per_chunk[0]["level"] == "CONFIDENTIAL"
        assert result.sensitivity_per_chunk[1]["level"] == "RESTRICTED"
        assert result.sensitivity_per_chunk[2]["level"] == "PUBLIC"

        assert result.document_type == "construction_contract"
        assert result.is_valid_document is True

        assert len(result.languages_detected) == 3
        assert result.languages_detected[1]["language"] == "bg"

        assert "construction contract" in result.validation_reasoning.lower()

    @patch("contract_agent.data.pii_llm.llm_client")
    def test_pii_entities_tagged_with_source(self, mock_llm):
        """Every PII entity from Opus is tagged with source='opus'."""
        mock_llm.resolve_main_model.return_value = "eu.anthropic.claude-opus-4-6-v1"
        mock_llm.invoke.return_value = _mock_invoke_response(_valid_opus_response_json())

        result = analyze_document_with_opus(_sample_chunks(3), "doc.pdf", "t1")
        for entity in result.pii_entities:
            assert entity["source"] == "opus"


# =============================================================
# 2. Opus timeout — fail-open for infrastructure
# =============================================================


class TestOpusTimeout:
    """Verify graceful degradation when Opus times out."""

    @patch("contract_agent.data.pii_llm.llm_client")
    def test_timeout_returns_failed_result(self, mock_llm):
        """TimeoutError produces success=False with safe defaults."""
        mock_llm.resolve_main_model.return_value = "eu.anthropic.claude-opus-4-6-v1"
        mock_llm.invoke.side_effect = TimeoutError("Bedrock timed out after 60s")

        result = analyze_document_with_opus(_sample_chunks(3), "big.pdf", "t1")

        assert result.success is False
        assert "timed out" in result.error.lower()
        assert result.pii_entities == []
        assert result.sensitivity_per_chunk == []
        assert result.document_type == "other"
        assert result.is_valid_document is True  # fail-open
        assert result.languages_detected == []

    @patch("contract_agent.data.pii_llm.llm_client")
    def test_runtime_error_returns_failed_result(self, mock_llm):
        """RuntimeError (e.g., Bedrock 500) produces success=False."""
        mock_llm.resolve_main_model.return_value = "eu.anthropic.claude-opus-4-6-v1"
        mock_llm.invoke.side_effect = RuntimeError("Bedrock returned 500")

        result = analyze_document_with_opus(_sample_chunks(2), "file.docx", "t2")

        assert result.success is False
        assert "500" in result.error


# =============================================================
# 3. Malformed JSON — graceful degradation
# =============================================================


class TestMalformedJson:
    """Verify graceful handling of unparseable Opus responses."""

    @patch("contract_agent.data.pii_llm.llm_client")
    def test_invalid_json_returns_failed_result(self, mock_llm):
        """Non-JSON text produces success=False."""
        mock_llm.resolve_main_model.return_value = "eu.anthropic.claude-opus-4-6-v1"
        mock_llm.invoke.return_value = {
            "content": [{"type": "text", "text": "This is not valid JSON {{{"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 100, "output_tokens": 10},
        }

        result = analyze_document_with_opus(_sample_chunks(2), "doc.pdf", "t1")

        assert result.success is False
        assert "malformed json" in result.error.lower()

    @patch("contract_agent.data.pii_llm.llm_client")
    def test_json_array_instead_of_object(self, mock_llm):
        """JSON array (not object) produces success=False."""
        mock_llm.resolve_main_model.return_value = "eu.anthropic.claude-opus-4-6-v1"
        mock_llm.invoke.return_value = {
            "content": [{"type": "text", "text": "[1, 2, 3]"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 100, "output_tokens": 10},
        }

        result = analyze_document_with_opus(_sample_chunks(1), "doc.pdf", "t1")

        assert result.success is False
        assert "expected json object" in result.error.lower()

    @patch("contract_agent.data.pii_llm.llm_client")
    def test_empty_response_returns_failed_result(self, mock_llm):
        """Empty text in content block produces success=False."""
        mock_llm.resolve_main_model.return_value = "eu.anthropic.claude-opus-4-6-v1"
        mock_llm.invoke.return_value = {
            "content": [{"type": "text", "text": ""}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 100, "output_tokens": 0},
        }

        result = analyze_document_with_opus(_sample_chunks(1), "doc.pdf", "t1")

        assert result.success is False
        assert "empty response" in result.error.lower()

    def test_markdown_fences_stripped(self):
        """JSON wrapped in ```json ... ``` is still parsed correctly."""
        wrapped = '```json\n{"pii_entities": [], "sensitivity_per_chunk": [], "document_type": "other", "is_valid_document": true, "languages_detected": [], "validation_reasoning": "test"}\n```'
        result = _parse_response(wrapped, num_chunks=1)
        assert result.success is True
        assert result.document_type == "other"

    @patch("contract_agent.data.pii_llm.llm_client")
    def test_partial_json_missing_keys_uses_defaults(self, mock_llm):
        """JSON with missing keys produces safe defaults for those keys."""
        partial = {"document_type": "invoice"}  # Missing most keys
        mock_llm.resolve_main_model.return_value = "eu.anthropic.claude-opus-4-6-v1"
        mock_llm.invoke.return_value = _mock_invoke_response(partial)

        result = analyze_document_with_opus(_sample_chunks(1), "inv.pdf", "t1")

        assert result.success is True
        assert result.document_type == "invoice"
        assert result.pii_entities == []
        assert result.sensitivity_per_chunk == []
        assert result.is_valid_document is True
        assert result.languages_detected == []


# =============================================================
# 4. PII merge — defense-in-depth
# =============================================================


class TestPiiMerge:
    """Verify Opus + regex PII detections merge correctly."""

    def test_non_overlapping_detections_both_kept(self):
        """Non-overlapping detections from both sources are all preserved."""
        regex = [
            {"text": "1234567890", "label": "UNIK", "start": 0, "end": 10},
            {"text": "test@example.com", "label": "EMAIL", "start": 50, "end": 66},
        ]
        opus = [
            {"text": "John Smith", "label": "PERSON", "start": 20, "end": 30, "chunk_index": 0, "source": "opus"},
        ]
        merged = merge_pii_detections(regex, opus)
        assert len(merged) == 3
        # All entities present
        texts = {e["text"] for e in merged}
        assert texts == {"1234567890", "John Smith", "test@example.com"}

    def test_overlapping_regex_sovereign(self):
        """Overlapping detections: regex is sovereign, Opus dropped."""
        regex = [
            {"text": "John", "label": "PERSON", "start": 10, "end": 14},
        ]
        opus = [
            {"text": "John Smith", "label": "PERSON", "start": 10, "end": 20, "chunk_index": 0, "source": "opus"},
        ]
        merged = merge_pii_detections(regex, opus)
        # Regex sovereign: regex kept, overlapping Opus dropped
        assert len(merged) == 1
        assert merged[0]["text"] == "John"
        assert merged[0]["source"] == "regex"

    def test_regex_entities_tagged_with_source(self):
        """Regex entities are tagged with source='regex' during merge."""
        regex = [
            {"text": "+359 888 123", "label": "PHONE", "start": 0, "end": 12},
        ]
        merged = merge_pii_detections(regex, [])
        assert merged[0]["source"] == "regex"

    def test_empty_both_sources(self):
        """Empty inputs produce empty output."""
        assert merge_pii_detections([], []) == []

    def test_opus_only_detections(self):
        """Only Opus detections (no regex) are returned with source tag."""
        opus = [
            {"text": "Ahmed", "label": "PERSON", "start": 5, "end": 10, "chunk_index": 0, "source": "opus"},
        ]
        merged = merge_pii_detections([], opus)
        assert len(merged) == 1
        assert merged[0]["source"] == "opus"


# =============================================================
# 5. Sensitivity metadata on chunks
# =============================================================


class TestSensitivityMetadata:
    """Verify sensitivity classifications are written as chunk metadata."""

    def test_get_sensitivity_for_known_chunk(self):
        """Known chunk index returns the classified level."""
        result = DocumentAnalysisResult(
            sensitivity_per_chunk=[
                {"chunk_index": 0, "level": "CONFIDENTIAL", "reasoning": "test"},
                {"chunk_index": 1, "level": "PUBLIC", "reasoning": "test"},
            ],
            success=True,
        )
        assert get_sensitivity_for_chunk(result, 0) == "CONFIDENTIAL"
        assert get_sensitivity_for_chunk(result, 1) == "PUBLIC"

    def test_get_sensitivity_for_unknown_chunk(self):
        """Unknown chunk index returns INTERNAL default (safe for RBAC)."""
        result = DocumentAnalysisResult(success=True)
        assert get_sensitivity_for_chunk(result, 99) == SENSITIVITY_DEFAULT
        assert SENSITIVITY_DEFAULT == "INTERNAL"

    def test_get_sensitivity_on_failed_analysis(self):
        """Failed Opus analysis returns INTERNAL for all chunks."""
        result = DocumentAnalysisResult(success=False, error="timeout")
        assert get_sensitivity_for_chunk(result, 0) == "INTERNAL"
        assert get_sensitivity_for_chunk(result, 1) == "INTERNAL"

    def test_invalid_sensitivity_level_clamped(self):
        """Parse response clamps unknown sensitivity levels to INTERNAL."""
        data = {
            "pii_entities": [],
            "sensitivity_per_chunk": [
                {"chunk_index": 0, "level": "ULTRA_SECRET", "reasoning": "test"},
            ],
            "document_type": "other",
            "is_valid_document": True,
            "languages_detected": [],
            "validation_reasoning": "test",
        }
        result = _parse_response(json.dumps(data), num_chunks=1)
        assert result.sensitivity_per_chunk[0]["level"] == "INTERNAL"


# =============================================================
# 6. Document validation — log but do NOT reject
# =============================================================


class TestDocumentValidation:
    """Verify invalid documents are flagged but not rejected."""

    @patch("contract_agent.data.pii_llm.llm_client")
    def test_invalid_document_still_returns_success(self, mock_llm):
        """is_valid_document=False does not prevent success=True."""
        response = _valid_opus_response_json()
        response["is_valid_document"] = False
        response["validation_reasoning"] = "This appears to be a restaurant menu."

        mock_llm.resolve_main_model.return_value = "eu.anthropic.claude-opus-4-6-v1"
        mock_llm.invoke.return_value = _mock_invoke_response(response)

        result = analyze_document_with_opus(_sample_chunks(3), "menu.pdf", "t1")

        assert result.success is True
        assert result.is_valid_document is False
        assert "restaurant menu" in result.validation_reasoning.lower()

    def test_non_bool_is_valid_defaults_to_true(self):
        """Non-boolean is_valid_document defaults to True (fail-open)."""
        data = {
            "pii_entities": [],
            "sensitivity_per_chunk": [],
            "document_type": "other",
            "is_valid_document": "maybe",
            "languages_detected": [],
            "validation_reasoning": "test",
        }
        result = _parse_response(json.dumps(data), num_chunks=1)
        assert result.is_valid_document is True


# =============================================================
# 7. Model routing — Opus NOT Sonnet
# =============================================================


class TestModelRouting:
    """Verify resolve_main_model() (Opus) is used."""

    @patch("contract_agent.data.pii_llm.llm_client")
    def test_uses_resolve_main_model(self, mock_llm):
        """analyze_document_with_opus calls resolve_main_model, NOT resolve_classifier_model."""
        mock_llm.resolve_main_model.return_value = "eu.anthropic.claude-opus-4-6-v1"
        mock_llm.invoke.return_value = _mock_invoke_response(_valid_opus_response_json())

        analyze_document_with_opus(_sample_chunks(1), "doc.pdf", "t1")

        mock_llm.resolve_main_model.assert_called_once()
        # resolve_classifier_model should NOT be called
        mock_llm.resolve_classifier_model.assert_not_called()

    @patch("contract_agent.data.pii_llm.llm_client")
    def test_model_id_passed_to_invoke(self, mock_llm):
        """The resolved model ID is passed as the model= argument to invoke."""
        mock_llm.resolve_main_model.return_value = "eu.anthropic.claude-opus-4-6-v1"
        mock_llm.invoke.return_value = _mock_invoke_response(_valid_opus_response_json())

        analyze_document_with_opus(_sample_chunks(1), "doc.pdf", "t1")

        invoke_kwargs = mock_llm.invoke.call_args
        assert invoke_kwargs.kwargs["model"] == "eu.anthropic.claude-opus-4-6-v1"

    @patch("contract_agent.data.pii_llm.llm_client")
    def test_temperature_zero(self, mock_llm):
        """Temperature is set to 0.0 for deterministic output."""
        mock_llm.resolve_main_model.return_value = "eu.anthropic.claude-opus-4-6-v1"
        mock_llm.invoke.return_value = _mock_invoke_response(_valid_opus_response_json())

        analyze_document_with_opus(_sample_chunks(1), "doc.pdf", "t1")

        invoke_kwargs = mock_llm.invoke.call_args
        assert invoke_kwargs.kwargs["temperature"] == 0.0

    @patch("contract_agent.data.pii_llm.llm_client")
    def test_max_tokens_set(self, mock_llm):
        """max_tokens is set to 8192 for structured JSON output (P05-PERF)."""
        mock_llm.resolve_main_model.return_value = "eu.anthropic.claude-opus-4-6-v1"
        mock_llm.invoke.return_value = _mock_invoke_response(_valid_opus_response_json())

        analyze_document_with_opus(_sample_chunks(1), "doc.pdf", "t1")

        invoke_kwargs = mock_llm.invoke.call_args
        assert invoke_kwargs.kwargs["max_tokens"] == 8192


# =============================================================
# 8. Edge cases — empty chunks, single chunk, large documents
# =============================================================


class TestEdgeCases:
    """Verify behavior on boundary inputs."""

    def test_empty_chunks_returns_success(self):
        """Empty chunk list returns immediately with success=True."""
        result = analyze_document_with_opus([], "empty.pdf", "t1")
        assert result.success is True
        assert result.pii_entities == []

    @patch("contract_agent.data.pii_llm.llm_client")
    def test_single_chunk(self, mock_llm):
        """Single-chunk document is handled correctly."""
        response = {
            "pii_entities": [
                {"text": "Maria Ivanova", "label": "PERSON", "chunk_index": 0, "start": 5, "end": 18},
            ],
            "sensitivity_per_chunk": [
                {"chunk_index": 0, "level": "INTERNAL", "reasoning": "Standard clause"},
            ],
            "document_type": "correspondence",
            "is_valid_document": True,
            "languages_detected": [
                {"chunk_index": 0, "language": "bg"},
            ],
            "validation_reasoning": "Short correspondence document.",
        }
        mock_llm.resolve_main_model.return_value = "eu.anthropic.claude-opus-4-6-v1"
        mock_llm.invoke.return_value = _mock_invoke_response(response)

        result = analyze_document_with_opus(_sample_chunks(1), "letter.pdf", "t1")

        assert result.success is True
        assert len(result.pii_entities) == 1
        assert result.document_type == "correspondence"

    def test_chunk_index_out_of_range_clamped(self):
        """Chunk index beyond document length is clamped to 0."""
        data = {
            "pii_entities": [
                {"text": "Test", "label": "PERSON", "chunk_index": 999, "start": 0, "end": 4},
            ],
            "sensitivity_per_chunk": [
                {"chunk_index": -1, "level": "PUBLIC", "reasoning": "test"},
            ],
            "document_type": "other",
            "is_valid_document": True,
            "languages_detected": [],
            "validation_reasoning": "test",
        }
        result = _parse_response(json.dumps(data), num_chunks=2)
        assert result.pii_entities[0]["chunk_index"] == 0
        assert result.sensitivity_per_chunk[0]["chunk_index"] == 0

    def test_unknown_document_type_defaults_to_other(self):
        """Unknown document_type string defaults to 'other'."""
        data = {
            "pii_entities": [],
            "sensitivity_per_chunk": [],
            "document_type": "unknown_type_xyz",
            "is_valid_document": True,
            "languages_detected": [],
            "validation_reasoning": "test",
        }
        result = _parse_response(json.dumps(data), num_chunks=1)
        assert result.document_type == "other"


# =============================================================
# 9. Language detection helper
# =============================================================


class TestLanguageDetection:
    """Verify per-chunk language lookup."""

    def test_get_language_for_known_chunk(self):
        """Known chunk index returns the detected language."""
        result = DocumentAnalysisResult(
            languages_detected=[
                {"chunk_index": 0, "language": "bg"},
                {"chunk_index": 1, "language": "ar"},
            ],
            success=True,
        )
        assert get_language_for_chunk(result, 0) == "bg"
        assert get_language_for_chunk(result, 1) == "ar"

    def test_get_language_for_unknown_chunk(self):
        """Unknown chunk index returns 'en' default."""
        result = DocumentAnalysisResult(success=True)
        assert get_language_for_chunk(result, 99) == "en"


# =============================================================
# 10. User message construction
# =============================================================


class TestBuildUserMessage:
    """Verify the user message has correct chunk boundary markers."""

    def test_chunk_markers_present(self):
        """Each chunk is delimited with --- CHUNK N --- markers."""
        chunks = _sample_chunks(3)
        msg = _build_user_message(chunks, "test.pdf")

        assert "Document: test.pdf" in msg
        assert "--- CHUNK 0 ---" in msg
        assert "--- CHUNK 1 ---" in msg
        assert "--- CHUNK 2 ---" in msg
        for chunk in chunks:
            assert chunk["text"] in msg

    def test_empty_chunks_message(self):
        """Empty chunks list produces message with just the filename."""
        msg = _build_user_message([], "empty.pdf")
        assert "Document: empty.pdf" in msg


# =============================================================
# 11. Integration — ingest_file calls Opus and writes metadata
# =============================================================


class TestIngestIntegration:
    """Verify ingest_file integrates Opus analysis into the pipeline."""

    @patch("contract_agent.data.ingest.store_in_chromadb")
    @patch("contract_agent.data.ingest._run_opus_analysis")
    @patch("contract_agent.data.ingest._detect_and_chunk")
    @patch("contract_agent.data.ingest._extract_text")
    def test_opus_metadata_in_result(
        self, mock_extract, mock_chunk, mock_opus, mock_store
    ):
        """ingest_file includes Opus analysis results in the status dict."""
        from contract_agent.data.ingest import ingest_file
        import tempfile, os

        # Create a real temp file so os.path.basename works
        with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as f:
            f.write(b"test content")
            tmp_path = f.name

        try:
            mock_extract.return_value = [{"page": 1, "text": "test content"}]
            mock_chunk.return_value = ("prose", [
                {"text": "chunk 0 text", "pages": [1], "heading": "H1"},
                {"text": "chunk 1 text", "pages": [1], "heading": "H2"},
            ])
            mock_opus.return_value = DocumentAnalysisResult(
                pii_entities=[],
                sensitivity_per_chunk=[
                    {"chunk_index": 0, "level": "CONFIDENTIAL", "reasoning": "test"},
                    {"chunk_index": 1, "level": "PUBLIC", "reasoning": "test"},
                ],
                document_type="construction_contract",
                is_valid_document=True,
                languages_detected=[
                    {"chunk_index": 0, "language": "en"},
                    {"chunk_index": 1, "language": "bg"},
                ],
                validation_reasoning="Valid contract.",
                success=True,
            )
            mock_store.return_value = 2

            result = ingest_file(
                tmp_path,
                tenant_id="tenant_test",
                sensitivity_level=0,
            )

            assert result["status"] == "ingested"
            assert result["opus_analysis_success"] is True
            assert result["opus_document_type"] == "construction_contract"
            assert result["opus_is_valid_document"] is True
        finally:
            os.unlink(tmp_path)

    @patch("contract_agent.data.ingest.store_in_chromadb")
    @patch("contract_agent.data.ingest._run_opus_analysis")
    @patch("contract_agent.data.ingest._detect_and_chunk")
    @patch("contract_agent.data.ingest._extract_text")
    def test_opus_failure_does_not_break_ingestion(
        self, mock_extract, mock_chunk, mock_opus, mock_store
    ):
        """Opus failure still allows ingestion to proceed with defaults."""
        from contract_agent.data.ingest import ingest_file
        import tempfile, os

        with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as f:
            f.write(b"test content")
            tmp_path = f.name

        try:
            mock_extract.return_value = [{"page": 1, "text": "test content"}]
            mock_chunk.return_value = ("prose", [
                {"text": "chunk 0 text", "pages": [1], "heading": "H1"},
            ])
            mock_opus.return_value = DocumentAnalysisResult(
                success=False,
                error="Bedrock timed out",
            )
            mock_store.return_value = 1

            result = ingest_file(
                tmp_path,
                tenant_id="tenant_test",
                sensitivity_level=0,
            )

            assert result["status"] == "ingested"
            assert result["opus_analysis_success"] is False
            assert result["opus_document_type"] == "other"  # default
        finally:
            os.unlink(tmp_path)

    @patch("contract_agent.data.ingest.store_in_chromadb")
    @patch("contract_agent.data.ingest._run_opus_analysis")
    @patch("contract_agent.data.ingest._detect_and_chunk")
    @patch("contract_agent.data.ingest._extract_text")
    def test_chunks_annotated_with_sensitivity_and_language(
        self, mock_extract, mock_chunk, mock_opus, mock_store
    ):
        """Chunks passed to store_in_chromadb have sensitivity and language metadata."""
        from contract_agent.data.ingest import ingest_file
        import tempfile, os

        with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as f:
            f.write(b"test content")
            tmp_path = f.name

        try:
            chunks = [
                {"text": "chunk 0 text", "pages": [1], "heading": "H1"},
                {"text": "chunk 1 text", "pages": [2], "heading": "H2"},
            ]
            mock_extract.return_value = [{"page": 1, "text": "test"}]
            mock_chunk.return_value = ("prose", chunks)
            mock_opus.return_value = DocumentAnalysisResult(
                sensitivity_per_chunk=[
                    {"chunk_index": 0, "level": "RESTRICTED", "reasoning": "bank details"},
                    {"chunk_index": 1, "level": "PUBLIC", "reasoning": "generic"},
                ],
                languages_detected=[
                    {"chunk_index": 0, "language": "en"},
                    {"chunk_index": 1, "language": "bg"},
                ],
                document_type="construction_contract",
                is_valid_document=True,
                success=True,
            )
            mock_store.return_value = 2

            ingest_file(tmp_path, tenant_id="t1", sensitivity_level=0)

            # Verify the chunks passed to store_in_chromadb have the metadata
            store_call_args = mock_store.call_args
            stored_chunks = store_call_args.args[0] if store_call_args.args else store_call_args.kwargs.get("chunks")
            # The chunks are mutated in place, so check the original list
            assert chunks[0]["opus_sensitivity"] == "RESTRICTED"
            assert chunks[0]["language"] == "en"
            assert chunks[1]["opus_sensitivity"] == "PUBLIC"
            assert chunks[1]["language"] == "bg"
            assert chunks[0]["opus_document_type"] == "construction_contract"
        finally:
            os.unlink(tmp_path)

    @patch("contract_agent.data.ingest.store_in_chromadb")
    @patch("contract_agent.data.ingest._run_opus_analysis")
    @patch("contract_agent.data.ingest._detect_and_chunk")
    @patch("contract_agent.data.ingest._extract_text")
    def test_invalid_document_logged_not_rejected(
        self, mock_extract, mock_chunk, mock_opus, mock_store
    ):
        """Invalid document from Opus is logged but ingestion continues."""
        from contract_agent.data.ingest import ingest_file
        import tempfile, os

        with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as f:
            f.write(b"menu items")
            tmp_path = f.name

        try:
            mock_extract.return_value = [{"page": 1, "text": "menu items"}]
            mock_chunk.return_value = ("prose", [
                {"text": "menu items text", "pages": [1], "heading": "Menu"},
            ])
            mock_opus.return_value = DocumentAnalysisResult(
                document_type="other",
                is_valid_document=False,
                validation_reasoning="This is a restaurant menu.",
                success=True,
            )
            mock_store.return_value = 1

            result = ingest_file(tmp_path, tenant_id="t1")

            # Ingestion proceeds despite invalid document
            assert result["status"] == "ingested"
            assert result["opus_is_valid_document"] is False
        finally:
            os.unlink(tmp_path)


# =============================================================
# 12. _parse_response defensive validation
# =============================================================


class TestParseResponseDefensive:
    """Verify _parse_response handles malformed sub-fields gracefully."""

    def test_non_list_pii_entities_ignored(self):
        """Non-list pii_entities field produces empty list."""
        data = {
            "pii_entities": "not a list",
            "sensitivity_per_chunk": [],
            "document_type": "other",
            "is_valid_document": True,
            "languages_detected": [],
            "validation_reasoning": "test",
        }
        result = _parse_response(json.dumps(data), num_chunks=1)
        assert result.pii_entities == []

    def test_non_dict_items_in_pii_entities_skipped(self):
        """Non-dict items inside pii_entities list are skipped."""
        data = {
            "pii_entities": [
                "not a dict",
                42,
                {"text": "Valid", "label": "PERSON", "chunk_index": 0, "start": 0, "end": 5},
            ],
            "sensitivity_per_chunk": [],
            "document_type": "other",
            "is_valid_document": True,
            "languages_detected": [],
            "validation_reasoning": "test",
        }
        result = _parse_response(json.dumps(data), num_chunks=1)
        assert len(result.pii_entities) == 1
        assert result.pii_entities[0]["text"] == "Valid"

    def test_all_valid_sensitivity_levels_accepted(self):
        """All 4 valid sensitivity levels are accepted without clamping."""
        for level in VALID_SENSITIVITY_LEVELS:
            data = {
                "pii_entities": [],
                "sensitivity_per_chunk": [{"chunk_index": 0, "level": level, "reasoning": "t"}],
                "document_type": "other",
                "is_valid_document": True,
                "languages_detected": [],
                "validation_reasoning": "test",
            }
            result = _parse_response(json.dumps(data), num_chunks=1)
            assert result.sensitivity_per_chunk[0]["level"] == level

    def test_malformed_chunk_index_skipped(self):
        """F01-B: entity with non-castable chunk_index is skipped, not crash."""
        data = {
            "pii_entities": [
                {"text": "Bad", "label": "PERSON", "chunk_index": "abc", "start": 0, "end": 3},
                {"text": "Good", "label": "PERSON", "chunk_index": 0, "start": 10, "end": 14},
            ],
            "sensitivity_per_chunk": [],
            "document_type": "other",
            "is_valid_document": True,
            "languages_detected": [],
            "validation_reasoning": "test",
        }
        result = _parse_response(json.dumps(data), num_chunks=1)
        assert len(result.pii_entities) == 1
        assert result.pii_entities[0]["text"] == "Good"

    def test_malformed_sensitivity_chunk_index_skipped(self):
        """F01-B: sensitivity entry with non-castable chunk_index is skipped."""
        data = {
            "pii_entities": [],
            "sensitivity_per_chunk": [
                {"chunk_index": "bad", "level": "PUBLIC", "reasoning": "test"},
                {"chunk_index": 0, "level": "INTERNAL", "reasoning": "ok"},
            ],
            "document_type": "other",
            "is_valid_document": True,
            "languages_detected": [],
            "validation_reasoning": "test",
        }
        result = _parse_response(json.dumps(data), num_chunks=1)
        assert len(result.sensitivity_per_chunk) == 1
        assert result.sensitivity_per_chunk[0]["level"] == "INTERNAL"

    def test_invalid_pii_label_clamped_to_person(self):
        """S03-B: unknown PII label is clamped to PERSON."""
        data = {
            "pii_entities": [
                {"text": "Test", "label": "UNKNOWN_LABEL", "chunk_index": 0, "start": 0, "end": 4},
            ],
            "sensitivity_per_chunk": [],
            "document_type": "other",
            "is_valid_document": True,
            "languages_detected": [],
            "validation_reasoning": "test",
        }
        result = _parse_response(json.dumps(data), num_chunks=1)
        assert result.pii_entities[0]["label"] == "PERSON"

    def test_validation_reasoning_truncated(self):
        """S07-SEC: validation_reasoning is truncated to 500 chars."""
        long_reasoning = "x" * 1000
        data = {
            "pii_entities": [],
            "sensitivity_per_chunk": [],
            "document_type": "other",
            "is_valid_document": True,
            "languages_detected": [],
            "validation_reasoning": long_reasoning,
        }
        result = _parse_response(json.dumps(data), num_chunks=1)
        assert len(result.validation_reasoning) == 500


# =============================================================
# 13. Per-chunk merge — new algorithm (S01-B + F02-B + T01-TQ)
# =============================================================


class TestPerChunkMerge:
    """Verify the per-chunk, regex-sovereign merge algorithm."""

    def test_regex_sovereign_same_chunk_overlap(self):
        """Regex at (10,14) + Opus at (10,20) same chunk: regex kept, Opus dropped."""
        regex = [
            {"text": "John", "label": "PERSON", "start": 10, "end": 14, "chunk_index": 0},
        ]
        opus = [
            {"text": "John Smith", "label": "PERSON", "start": 10, "end": 20,
             "chunk_index": 0, "source": "opus"},
        ]
        merged = merge_pii_detections(regex, opus)
        assert len(merged) == 1
        assert merged[0]["text"] == "John"
        assert merged[0]["source"] == "regex"

    def test_different_chunks_both_kept(self):
        """Regex at (10,14) chunk 0 + Opus at (10,14) chunk 1: both kept."""
        regex = [
            {"text": "John", "label": "PERSON", "start": 10, "end": 14, "chunk_index": 0},
        ]
        opus = [
            {"text": "John", "label": "PERSON", "start": 10, "end": 14,
             "chunk_index": 1, "source": "opus"},
        ]
        merged = merge_pii_detections(regex, opus)
        assert len(merged) == 2

    def test_opus_fabricated_does_not_suppress_regex(self):
        """Opus fabricated (0, 99999) does NOT suppress any regex entities."""
        regex = [
            {"text": "1234567890", "label": "UNIK", "start": 20, "end": 30, "chunk_index": 0},
        ]
        opus = [
            {"text": "all text", "label": "PERSON", "start": 0, "end": 99999,
             "chunk_index": 0, "source": "opus"},
        ]
        merged = merge_pii_detections(regex, opus)
        # regex is always kept; opus overlaps regex so opus is dropped
        assert len(merged) == 1
        assert merged[0]["source"] == "regex"

    def test_staggered_overlap_regex_kept(self):
        """Staggered: regex (8,11) + Opus (10,20): regex kept, Opus dropped."""
        regex = [
            {"text": "abc", "label": "PERSON", "start": 8, "end": 11, "chunk_index": 0},
        ]
        opus = [
            {"text": "bcdefghij", "label": "PERSON", "start": 10, "end": 20,
             "chunk_index": 0, "source": "opus"},
        ]
        merged = merge_pii_detections(regex, opus)
        assert len(merged) == 1
        assert merged[0]["source"] == "regex"
        assert merged[0]["start"] == 8

    def test_opus_only_no_overlap_kept(self):
        """Opus-only entities (no regex overlap) are kept."""
        opus = [
            {"text": "Ahmed", "label": "PERSON", "start": 5, "end": 10,
             "chunk_index": 0, "source": "opus"},
            {"text": "Fatima", "label": "PERSON", "start": 30, "end": 36,
             "chunk_index": 0, "source": "opus"},
        ]
        merged = merge_pii_detections([], opus)
        assert len(merged) == 2


# =============================================================
# 14. Integration: regex fires when Opus fails (T01-TQ)
# =============================================================


class TestRegexSovereignFloorOnOpusFailure:
    """Defense-in-depth contract: regex PII detection is the sovereign
    floor. When Opus fails, regex MUST still detect structured PII
    (emails, phone numbers) without any mock on detect_pii."""

    @patch("contract_agent.data.ingest._run_opus_analysis")
    @patch("contract_agent.data.ingest.store_in_chromadb")
    @patch("contract_agent.data.ingest._detect_and_chunk")
    @patch("contract_agent.data.ingest._extract_text")
    def test_regex_detects_pii_when_opus_fails(
        self, mock_extract, mock_chunk, mock_store, mock_opus
    ):
        """Opus returns success=False. detect_pii is NOT mocked -- the
        real regex pipeline runs. Chunks containing an email and phone
        number must still have PII pseudonymized."""
        from contract_agent.data.ingest import ingest_file
        import tempfile, os

        # Chunk text deliberately contains PII that regex will catch
        chunk_text = (
            "Contact person: someone at test@example.com or call "
            "+359 888 123 456 for further details."
        )

        with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as f:
            f.write(chunk_text.encode())
            tmp_path = f.name

        try:
            mock_extract.return_value = [{"page": 1, "text": chunk_text}]
            mock_chunk.return_value = ("prose", [
                {"text": chunk_text, "pages": [1], "heading": "H1"},
            ])
            # Opus fails -- regex must still run
            mock_opus.return_value = DocumentAnalysisResult(
                success=False,
                error="Bedrock timed out",
            )
            mock_store.return_value = 1

            result = ingest_file(
                tmp_path,
                tenant_id="tenant_regex_floor",
                sensitivity_level=0,
            )

            assert result["status"] == "ingested"
            # _process_pii mutates chunks in place, so the chunk list
            # passed to _detect_and_chunk (same object) has been modified.
            # The mock_chunk return value is the same list object.
            chunk_after = mock_chunk.return_value[1][0]["text"]
            # Original email and phone should be replaced by regex
            assert "test@example.com" not in chunk_after
            assert "+359 888 123 456" not in chunk_after
            # PII mapping count should be > 0
            assert result.get("pii_entities_found", 0) > 0
        finally:
            os.unlink(tmp_path)


# =============================================================
# 15. Trust boundary tags in user message (S02-SEC)
# =============================================================


class TestTrustBoundaryTags:
    """Verify chunk text is wrapped in <document_content> tags."""

    def test_document_content_tags_present(self):
        """Each chunk's text is wrapped in <document_content> tags."""
        chunks = _sample_chunks(2)
        msg = _build_user_message(chunks, "test.pdf")
        assert msg.count("<document_content>") == 2
        assert msg.count("</document_content>") == 2
        for chunk in chunks:
            assert f"<document_content>\n{chunk['text']}\n</document_content>" in msg

    def test_filename_sanitized(self):
        """S03-SEC: filenames are sanitized in the user message."""
        chunks = _sample_chunks(1)
        msg = _build_user_message(chunks, "evil<script>alert(1)</script>.pdf")
        assert "<script>" not in msg
        assert "evil_script_alert_1___script_.pdf" in msg

    def test_filename_truncated(self):
        """S03-SEC: filenames longer than 100 chars are truncated."""
        long_name = "a" * 200 + ".pdf"
        chunks = _sample_chunks(1)
        msg = _build_user_message(chunks, long_name)
        # The sanitized name should use at most 100 chars of the original
        assert "Document: " in msg
        # Find the filename in the message
        doc_line = [l for l in msg.split("\n") if l.startswith("Document: ")][0]
        actual_name = doc_line.replace("Document: ", "")
        assert len(actual_name) <= 100


# =============================================================
# 16. Sensitivity/language lookup index caching (P01-PERF)
# =============================================================


class TestLookupIndexCaching:
    """Verify dict index is built once and reused."""

    def test_sensitivity_index_cached(self):
        """Index is built on first call, reused on subsequent calls."""
        result = DocumentAnalysisResult(
            sensitivity_per_chunk=[
                {"chunk_index": 0, "level": "CONFIDENTIAL", "reasoning": "t"},
                {"chunk_index": 1, "level": "PUBLIC", "reasoning": "t"},
            ],
            success=True,
        )
        assert get_sensitivity_for_chunk(result, 0) == "CONFIDENTIAL"
        assert hasattr(result, '_sensitivity_index')
        # Subsequent call uses cache
        assert get_sensitivity_for_chunk(result, 1) == "PUBLIC"
        # Unknown chunk still returns default
        assert get_sensitivity_for_chunk(result, 99) == SENSITIVITY_DEFAULT

    def test_language_index_cached(self):
        """Index is built on first call, reused on subsequent calls."""
        result = DocumentAnalysisResult(
            languages_detected=[
                {"chunk_index": 0, "language": "bg"},
                {"chunk_index": 1, "language": "ar"},
            ],
            success=True,
        )
        assert get_language_for_chunk(result, 0) == "bg"
        assert hasattr(result, '_language_index')
        assert get_language_for_chunk(result, 1) == "ar"
        assert get_language_for_chunk(result, 99) == "en"


# =============================================================
# Opus input-size guard (Cycle 2)
# =============================================================


class TestOpusInputSizeGuard:
    """Tests for the Cycle 2 input-size guard.

    Before Cycle 2, a 200+ page document could be fed to Opus and blow
    past the 200K context window — wasting $0.975 and 60 seconds per
    guaranteed failure. The guard:

      - Estimates tokens via len(text) / 4
      - Soft cap 150K: split chunks into halves and recurse once
      - Hard cap 180K: skip with structured log, fall back to regex-only
      - Max recursion depth 1: one pass of halving is enough
    """

    def test_small_chunks_call_opus_once_no_split(self, monkeypatch):
        """Chunks under the soft cap call Opus exactly once with no
        splitting. Contract: the guard is transparent to typical
        small/medium documents."""
        from contract_agent.data import pii_llm

        chunks = _sample_chunks(3)
        call_count = [0]

        def fake_invoke(**kwargs):
            call_count[0] += 1
            return _mock_invoke_response(_valid_opus_response_json(3))

        monkeypatch.setattr(pii_llm.llm_client, "invoke", fake_invoke)

        result = analyze_document_with_opus(chunks, "small.pdf", "tenant-a")

        assert call_count[0] == 1
        assert result.success is True
        assert len(result.pii_entities) == 3

    def test_oversized_chunks_split_into_halves_and_merge(self, monkeypatch):
        """Chunks over the soft cap are split into halves; each half
        triggers its own Opus call; results are merged into a single
        DocumentAnalysisResult. Contract: the caller sees one merged
        result even though Opus was called twice."""
        from contract_agent.data import pii_llm

        # Build chunks whose combined token estimate clearly exceeds
        # the 150K soft cap (but below the 180K hard cap so we get the
        # split path, not the skip path). 16 chunks of ~10K tokens each
        # => ~160K tokens total.
        big_text = "x" * 40_000  # ~10K tokens each
        chunks = [{"text": big_text, "pages": [i]} for i in range(16)]

        call_count = [0]
        call_chunk_counts = []

        def fake_invoke(**kwargs):
            call_count[0] += 1
            # Inspect the user message to see how many chunks this call received
            user_msg = kwargs["messages"][0]["content"]
            call_chunk_counts.append(user_msg.count("--- CHUNK "))
            return _mock_invoke_response({
                "pii_entities": [],
                "sensitivity_per_chunk": [],
                "document_type": "construction_contract",
                "is_valid_document": True,
                "languages_detected": [],
                "validation_reasoning": "analyzed half",
            })

        monkeypatch.setattr(pii_llm.llm_client, "invoke", fake_invoke)

        result = analyze_document_with_opus(chunks, "big.pdf", "tenant-a")

        # Opus was called for each half
        assert call_count[0] == 2
        # Each call received approximately half the chunks (8 each)
        assert sum(call_chunk_counts) == 16
        # Successful merge
        assert result.success is True

    def test_hard_cap_exceeds_triggers_skip_with_log(self, monkeypatch, caplog):
        """A chunk list above the hard cap is skipped entirely with
        a structured opus_ingestion_skipped log event. Contract: the
        caller sees success=False with error starting 'chunk_too_large'
        so the regex-only fallback path in ingest.py kicks in."""
        from contract_agent.data import pii_llm

        # 100 chunks * 40_000 chars = 4M chars ~ 1M tokens >> hard cap
        huge_text = "x" * 40_000
        chunks = [{"text": huge_text, "pages": [i]} for i in range(100)]

        call_count = [0]

        def fake_invoke(**kwargs):
            call_count[0] += 1
            return _mock_invoke_response(_valid_opus_response_json(3))

        monkeypatch.setattr(pii_llm.llm_client, "invoke", fake_invoke)

        import logging
        caplog.set_level(logging.WARNING)
        result = analyze_document_with_opus(chunks, "huge.pdf", "tenant-a")

        # Opus never called
        assert call_count[0] == 0
        # Fail-closed result
        assert result.success is False
        assert "chunk_too_large" in (result.error or "")
        # Structured log event present
        skipped_events = [
            r for r in caplog.records
            if getattr(r, "event", "") == "opus_ingestion_skipped"
        ]
        assert len(skipped_events) >= 1

    def test_single_block_above_soft_cap_skipped(self, monkeypatch, caplog):
        """A single chunk of ~500K tokens (no peers to split off against)
        is skipped — splitting peers cannot help when one chunk alone
        exceeds the cap. Contract: no infinite recursion, deterministic
        skip with log."""
        from contract_agent.data import pii_llm

        # 1 chunk of ~200K tokens (800K chars)
        chunks = [{"text": "y" * 800_000, "pages": [1]}]

        call_count = [0]

        def fake_invoke(**kwargs):
            call_count[0] += 1
            return _mock_invoke_response(_valid_opus_response_json(1))

        monkeypatch.setattr(pii_llm.llm_client, "invoke", fake_invoke)

        import logging
        caplog.set_level(logging.WARNING)
        result = analyze_document_with_opus(chunks, "single.pdf", "tenant-a")

        assert call_count[0] == 0
        assert result.success is False
        assert "chunk_too_large" in (result.error or "")

    def test_estimate_tokens_edge_cases(self):
        """Token estimator handles empty string, whitespace, and
        unicode-heavy text. Contract: the guard cannot divide-by-zero
        on edge cases."""
        from contract_agent.data.pii_llm import _estimate_tokens

        assert _estimate_tokens("") == 0
        assert _estimate_tokens("    ") == 1  # 4 chars / 4 = 1
        assert _estimate_tokens("hello") == 1  # 5 chars / 4 = 1
        # Unicode chars count as 1 each for len(); estimator does not
        # care about script.
        assert _estimate_tokens("абвгде") == 1  # 6 chars / 4 = 1

    def test_chunk_index_offset_after_split(self, monkeypatch):
        """When Opus is called on the second half of a split, its
        returned chunk_index values (0, 1, ...) must be shifted back to
        the global indexing (mid, mid+1, ...) so the merged result
        references the correct chunks."""
        from contract_agent.data import pii_llm

        # 16 chunks triggering a split at mid=8
        big_text = "x" * 40_000
        chunks = [{"text": big_text, "pages": [i]} for i in range(16)]

        call_num = [0]

        def fake_invoke(**kwargs):
            call_num[0] += 1
            # Each half gets 8 chunks; Opus returns chunk_index 0..7
            # for both halves. After offset adjustment the merged
            # result should reference indices 0..15 globally.
            return _mock_invoke_response({
                "pii_entities": [
                    {"text": "entity", "label": "PERSON",
                     "chunk_index": 0, "start": 0, "end": 6},
                    {"text": "entity", "label": "PERSON",
                     "chunk_index": 7, "start": 0, "end": 6},
                ],
                "sensitivity_per_chunk": [
                    {"chunk_index": 0, "level": "PUBLIC", "reasoning": "t"},
                    {"chunk_index": 7, "level": "CONFIDENTIAL", "reasoning": "t"},
                ],
                "document_type": "construction_contract",
                "is_valid_document": True,
                "languages_detected": [],
                "validation_reasoning": "half",
            })

        monkeypatch.setattr(pii_llm.llm_client, "invoke", fake_invoke)

        result = analyze_document_with_opus(chunks, "split.pdf", "tenant-a")

        # First half returned indices 0, 7 (kept as-is)
        # Second half returned 0, 7 — shifted to 8, 15 by the offset
        pii_indices = sorted(e["chunk_index"] for e in result.pii_entities)
        assert pii_indices == [0, 7, 8, 15]
        sens_indices = sorted(
            s["chunk_index"] for s in result.sensitivity_per_chunk
        )
        assert sens_indices == [0, 7, 8, 15]

    def test_split_partial_failure_still_merges(self, monkeypatch):
        """If one half fails but the other succeeds, the merged result
        reports success=True and includes what was analyzable.
        Contract: partial analysis is still useful, don't throw it away."""
        from contract_agent.data import pii_llm

        big_text = "x" * 40_000
        chunks = [{"text": big_text, "pages": [i]} for i in range(16)]

        call_num = [0]

        def fake_invoke(**kwargs):
            call_num[0] += 1
            if call_num[0] == 1:
                # First half succeeds
                return _mock_invoke_response({
                    "pii_entities": [],
                    "sensitivity_per_chunk": [
                        {"chunk_index": 0, "level": "PUBLIC", "reasoning": "x"}
                    ],
                    "document_type": "construction_contract",
                    "is_valid_document": True,
                    "languages_detected": [],
                    "validation_reasoning": "first",
                })
            # Second half raises (exception is caught by _invoke_opus_once)
            raise RuntimeError("second-half failed")

        monkeypatch.setattr(pii_llm.llm_client, "invoke", fake_invoke)

        result = analyze_document_with_opus(chunks, "half.pdf", "tenant-a")

        assert call_num[0] == 2
        # Merged result succeeds because at least one half did
        assert result.success is True
        assert len(result.sensitivity_per_chunk) == 1
