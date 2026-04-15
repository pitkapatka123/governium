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
    """Verify graceful degradation when Opus times out.

    T02 (Cycle 2 audit fix): Bedrock raises
    ``botocore.exceptions.ReadTimeoutError`` on wire timeouts, not the
    Python builtin ``TimeoutError``. Use the real exception class so
    a future refactor narrowing the blanket except clause still passes
    this boundary test.
    """

    @patch("contract_agent.data.pii_llm.llm_client")
    def test_timeout_returns_failed_result(self, mock_llm):
        """ReadTimeoutError produces success=False with safe defaults."""
        from botocore.exceptions import ReadTimeoutError

        mock_llm.resolve_main_model.return_value = (
            "eu.anthropic.claude-opus-4-6-v1"
        )
        mock_llm.invoke.side_effect = ReadTimeoutError(
            endpoint_url=(
                "https://bedrock-runtime.eu-central-1.amazonaws.com"
            ),
        )

        result = analyze_document_with_opus(_sample_chunks(3), "big.pdf", "t1")

        assert result.success is False
        # "Read timeout" is the rendered message — match on the
        # lowercase token so any future rendering tweak still passes.
        assert "timeout" in (result.error or "").lower()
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
        on edge cases.

        F01 (Cycle 2 multilingual audit fix): the estimator is now
        LANGUAGE-AWARE (EN=4, CJK=1.5, bg/ar=2, unknown=2) and uses
        math.ceil so any non-empty text returns >= 1. These assertions
        intentionally bake in the approximation: over-estimates are
        cheap (extra splits) while under-estimates silently blow the
        context window. The unknown fallback is CONSERVATIVE on purpose.
        """
        from contract_agent.data.pii_llm import _estimate_tokens

        assert _estimate_tokens("") == 0
        # Whitespace-only: no script detected, unknown bucket (divisor 2).
        # math.ceil(4 / 2) = 2. Previously this round-trip was 1 with
        # the Latin-assuming divisor 4.
        assert _estimate_tokens("    ") == 2
        # "hello" is Latin-dominant -> "en" -> divisor 4 -> ceil(5/4)=2
        # (math.ceil replaces floor division so a non-empty string is
        # never 0 tokens — a small but load-bearing change so empty and
        # non-empty texts are never conflated).
        assert _estimate_tokens("hello") == 2
        # "абвгде" is Cyrillic-dominant -> "bg" -> divisor 2 -> ceil(6/2)=3
        assert _estimate_tokens("абвгде") == 3

    def test_estimate_tokens_english_keeps_divisor_4(self):
        """F01 backward-compat: Latin/English text still uses divisor 4.

        40K chars of EN should estimate ~10K tokens (not the 20K a
        conservative unknown fallback would yield). This preserves the
        cap-trigger behavior for the dominant EN ingestion case.
        """
        from contract_agent.data.pii_llm import _estimate_tokens

        # 40_000 chars of straight EN contract text (Latin-dominant).
        en_text = "a" * 40_000
        estimated = _estimate_tokens(en_text)
        # EN divisor 4 => math.ceil(40000 / 4) = 10_000 tokens.
        # This is the pre-F01 behaviour preserved for the dominant
        # EN ingestion case.
        assert estimated == 10_000

    def test_estimate_tokens_cjk_uses_smaller_divisor(self):
        """F01 P0: CJK script uses divisor 1.5 — token-dense ideographs.

        100K chars of ZH must estimate >=50K tokens (divisor 1.5 yields
        ~67K) — NOT 25K as the old Latin-assuming estimator would return.
        The previous estimator silently masked context-window overflow
        for this exact DEC-063 multilingual target.
        """
        from contract_agent.data.pii_llm import _estimate_tokens

        # U+4E2D is 中 ("middle"), a very common CJK ideograph.
        cjk_text = "\u4e2d" * 100_000
        estimated = _estimate_tokens(cjk_text)
        # math.ceil(100000 / 1.5) = 66_667
        assert estimated >= 50_000
        assert estimated <= 70_000

    def test_estimate_tokens_japanese_hiragana_uses_cjk_divisor(self):
        """F01 P0: Hiragana counts as CJK (divisor 1.5).

        Japanese mixes Hiragana/Katakana/Kanji. Any dominant Japanese
        script must hit the CJK bucket; otherwise we under-estimate
        and silently exceed the context window.
        """
        from contract_agent.data.pii_llm import _estimate_tokens

        # U+3042 is あ (Hiragana 'a')
        ja_text = "\u3042" * 60_000
        estimated = _estimate_tokens(ja_text)
        # math.ceil(60000 / 1.5) = 40_000
        assert estimated >= 35_000
        assert estimated <= 45_000

    def test_estimate_tokens_korean_hangul_uses_cjk_divisor(self):
        """F01 P0: Hangul (Korean) counts as CJK (divisor 1.5)."""
        from contract_agent.data.pii_llm import _estimate_tokens

        # U+AC00 is 가 (Hangul syllable 'ga')
        ko_text = "\uac00" * 60_000
        estimated = _estimate_tokens(ko_text)
        assert estimated >= 35_000
        assert estimated <= 45_000

    def test_estimate_tokens_cyrillic_uses_divisor_2(self):
        """F01 P0: Cyrillic script uses divisor 2 (finer BPE than Latin).

        50K chars of BG must estimate >=25K tokens — NOT the 12.5K
        a Latin-assuming divisor-4 estimator would give.
        """
        from contract_agent.data.pii_llm import _estimate_tokens

        # U+0431 is б
        bg_text = "\u0431" * 50_000
        estimated = _estimate_tokens(bg_text)
        # math.ceil(50000 / 2) = 25_000
        assert estimated >= 25_000
        assert estimated <= 26_000

    def test_estimate_tokens_arabic_uses_divisor_2(self):
        """F01 P0: Arabic script uses divisor 2."""
        from contract_agent.data.pii_llm import _estimate_tokens

        # U+0627 is ا
        ar_text = "\u0627" * 50_000
        estimated = _estimate_tokens(ar_text)
        assert estimated >= 25_000
        assert estimated <= 26_000

    def test_estimate_tokens_unknown_script_defaults_to_2(self):
        """F01 P0: unknown scripts use the CONSERVATIVE divisor 2.

        DEC-note: do NOT optimize this back to 4. Missing the cap on
        an untagged dense script wastes $0.975 and a 60s timeout per
        document. Better to split unnecessarily than silently exceed
        the context window.
        """
        from contract_agent.data.pii_llm import _estimate_tokens

        # U+10A0 is a Georgian letter (not in any range our detector
        # recognizes at >30% density). Pure-Georgian text exercises the
        # unknown-script fallback.
        unknown_text = "\u10a0" * 40_000
        estimated = _estimate_tokens(unknown_text)
        # Conservative divisor 2 -> ceil(40000/2) = 20000
        assert estimated >= 20_000
        assert estimated <= 21_000

    def test_estimate_tokens_31pct_cjk_wins_priority(self):
        """TQ M04: at 31% CJK density the priority ordering (CJK > Cyrillic
        > Arabic > Latin) selects ``cjk`` and applies divisor 1.5. This
        seals the > threshold boundary — a mutation lowering the threshold
        or flipping priority order to Cyrillic-first would pick Cyrillic
        (divisor 2) instead and silently under-split dense documents.
        """
        from contract_agent.data.pii_llm import (
            _detect_script_for_estimation,
            _estimate_tokens,
        )

        # 310 CJK + 290 Cyrillic + 400 ASCII = 1000 non-whitespace chars
        text = (
            "\u4E00" * 310  # CJK ideograph "one" x 310 (31%)
            + "\u0410" * 290  # Cyrillic A x 290 (29%)
            + "a" * 400       # ASCII lowercase a x 400 (40%)
        )
        assert _detect_script_for_estimation(text) == "cjk"
        # CJK divisor is 1.5 -> ceil(1000 / 1.5) = 667
        estimated = _estimate_tokens(text)
        assert estimated == 667

    def test_estimate_tokens_29pct_cjk_falls_to_lower_priority(self):
        """TQ M04: at 29% CJK density (BELOW the 30% threshold) the CJK
        branch must NOT fire. The next-priority script above threshold
        wins. Here Cyrillic at 31% wins and divisor 2 applies — the
        estimator errs conservative relative to Latin (divisor 4) but
        not as tight as CJK (divisor 1.5).
        """
        from contract_agent.data.pii_llm import (
            _detect_script_for_estimation,
            _estimate_tokens,
        )

        # 290 CJK (29%) + 310 Cyrillic (31%) + 400 ASCII (40%) = 1000
        text = (
            "\u4E00" * 290  # CJK below threshold
            + "\u0410" * 310  # Cyrillic above threshold
            + "a" * 400       # Latin above threshold but lower priority
        )
        assert _detect_script_for_estimation(text) == "bg"
        # Cyrillic divisor is 2 -> ceil(1000 / 2) = 500
        estimated = _estimate_tokens(text)
        assert estimated == 500

    def test_estimate_tokens_all_below_30pct_falls_to_unknown(self):
        """TQ M04: when NO script passes the 30% threshold the detector
        returns ``unknown`` and the CONSERVATIVE divisor 2 applies. This
        protects a genuinely mixed-script document (e.g., a quadrilingual
        tender) from dropping to divisor 4 and silently exceeding the
        context window. A mutation lowering the threshold to 20% would
        pick one of the scripts below 30% and regress this safeguard.
        """
        from contract_agent.data.pii_llm import (
            _detect_script_for_estimation,
            _estimate_tokens,
        )

        # 4 scripts at exactly 25% each, none passes the 30% threshold.
        # 250 CJK + 250 Cyrillic + 250 Arabic + 250 ASCII = 1000 chars
        text = (
            "\u4E00" * 250  # CJK
            + "\u0410" * 250  # Cyrillic
            + "\u0627" * 250  # Arabic
            + "a" * 250       # ASCII Latin
        )
        assert _detect_script_for_estimation(text) == "unknown"
        # Unknown divisor is the conservative 2 -> ceil(1000 / 2) = 500
        estimated = _estimate_tokens(text)
        assert estimated == 500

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


# =============================================================
# Cycle 2 audit-fix additions (F02/F03/T01/T02/T03/T04/T05/S02)
# =============================================================


class TestMergeInvalidHalfDoesNotMaskValidHalf:
    """F02 (Cycle 2 audit fix): a failed half's default
    ``is_valid_document=True`` must NOT mask a successful half's
    ``False``. Previously the merge used a naive ``or`` across both
    halves, so a failure silently preserved validity."""

    def test_failed_half_with_default_true_cannot_override_succeeded_false(
        self,
    ):
        """r1=failure (default True), r2=success with False -> merged False."""
        from contract_agent.data.pii_llm import (
            _merge_split_results,
            DocumentAnalysisResult,
        )

        r1 = DocumentAnalysisResult(success=False, error="boom")
        # Default is_valid_document=True on failure — it must be ignored
        assert r1.is_valid_document is True
        r2 = DocumentAnalysisResult(
            success=True,
            is_valid_document=False,
            validation_reasoning="menu",
        )
        merged = _merge_split_results(r1, r2)
        # Only r2 (the success) counts; its False is load-bearing.
        assert merged.is_valid_document is False
        # Merge still succeeds (graceful degradation preserved).
        assert merged.success is True

    def test_both_halves_failed_gives_false(self):
        """r1=failure, r2=failure -> merged is_valid_document False.

        With both halves failed, neither contributed a valid-doc signal,
        so the merged is_valid_document is False (no positive evidence).
        """
        from contract_agent.data.pii_llm import (
            _merge_split_results,
            DocumentAnalysisResult,
        )

        r1 = DocumentAnalysisResult(success=False, error="a")
        r2 = DocumentAnalysisResult(success=False, error="b")
        merged = _merge_split_results(r1, r2)
        assert merged.is_valid_document is False
        assert merged.success is False

    def test_successful_true_is_load_bearing(self):
        """r1=success with True, r2=failure -> merged True.

        A successful half's True must still flow through when its peer
        failed. This is the common partial-split case.
        """
        from contract_agent.data.pii_llm import (
            _merge_split_results,
            DocumentAnalysisResult,
        )

        r1 = DocumentAnalysisResult(
            success=True,
            is_valid_document=True,
            validation_reasoning="real contract",
        )
        r2 = DocumentAnalysisResult(success=False, error="timeout")
        merged = _merge_split_results(r1, r2)
        assert merged.is_valid_document is True
        assert merged.success is True

    def test_both_halves_successful_conflicting_validity_true_wins(self):
        """r1=success/True, r2=success/False -> merged True.

        Cycle 2 Stage 3 TQ M01: seals the OR-gate semantic for the
        fourth quadrant of the (success x validity) matrix that the
        first three tests do not reach. When BOTH halves succeed but
        disagree on validity, any successfully-analyzed half reporting
        True MUST make the merged result True (at least one trustworthy
        signal of validity is enough to ingest).

        NOTE: This test SEALS the OR-truth-table semantic for the
        success/success quadrant. It does NOT exercise the F02 mutation
        (revert to naive ``r1.is_valid_document or r2.is_valid_document``)
        because when both halves succeed, the success-guard is a no-op
        and both expressions yield the same result. The actual F02
        mutation guard is
        test_invalid_first_half_reports_failure_does_not_mask_valid_second_half
        (Stage 2) -- that test must be preserved to defend against the
        regression.
        """
        from contract_agent.data.pii_llm import (
            _merge_split_results,
            DocumentAnalysisResult,
        )

        r1 = DocumentAnalysisResult(
            success=True,
            is_valid_document=True,
            validation_reasoning="looks like a contract",
        )
        r2 = DocumentAnalysisResult(
            success=True,
            is_valid_document=False,
            validation_reasoning="looks like a menu",
        )
        merged = _merge_split_results(r1, r2)
        # At least one successful half reported True -> merged True
        assert merged.is_valid_document is True
        assert merged.success is True

    def test_both_halves_successful_conflicting_validity_order_independent(
        self,
    ):
        """Same as above with halves swapped. The OR-gate must be
        order-independent; flipping the argument order cannot flip
        the outcome. TQ M01 completes the mutation-resistance matrix.
        """
        from contract_agent.data.pii_llm import (
            _merge_split_results,
            DocumentAnalysisResult,
        )

        r1 = DocumentAnalysisResult(
            success=True,
            is_valid_document=False,
            validation_reasoning="looks like a menu",
        )
        r2 = DocumentAnalysisResult(
            success=True,
            is_valid_document=True,
            validation_reasoning="looks like a contract",
        )
        merged_forward = _merge_split_results(r1, r2)
        merged_reverse = _merge_split_results(r2, r1)
        # Both orderings must agree (True beats False)
        assert merged_forward.is_valid_document is True
        assert merged_reverse.is_valid_document is True
        assert merged_forward.success is True
        assert merged_reverse.success is True


class TestOpusPartialCoverageLogging:
    """F03 (Cycle 2 audit fix): when exactly one split-half fails, the
    chunks in that half silently fall back to SENSITIVITY_DEFAULT=
    INTERNAL via ``get_sensitivity_for_chunk``. Previously this was
    INVISIBLE — the merged result reported ``success=True`` and no log
    fired. Now a structured ``opus_partial_coverage`` event identifies
    the uncovered chunk indices for CloudWatch alarms. Graceful
    degradation (success=True) is preserved."""

    def test_second_half_failure_logs_partial_coverage(
        self, monkeypatch, caplog,
    ):
        """r1 success (chunks 0-7), r2 failure (chunks 8-15) fires
        opus_partial_coverage with uncovered_chunk_indices=[8..15] and
        reason=opus_call_failed_on_second_half."""
        from contract_agent.data import pii_llm

        big_text = "x" * 40_000
        chunks = [{"text": big_text, "pages": [i]} for i in range(16)]

        call_num = [0]

        def fake_invoke(**kwargs):
            call_num[0] += 1
            if call_num[0] == 1:
                return _mock_invoke_response({
                    "pii_entities": [],
                    "sensitivity_per_chunk": [
                        {"chunk_index": 0, "level": "PUBLIC", "reasoning": "x"},
                    ],
                    "document_type": "construction_contract",
                    "is_valid_document": True,
                    "languages_detected": [],
                    "validation_reasoning": "first",
                })
            raise RuntimeError("second-half failed")

        monkeypatch.setattr(pii_llm.llm_client, "invoke", fake_invoke)

        import logging
        caplog.set_level(logging.WARNING)
        result = analyze_document_with_opus(chunks, "half.pdf", "tenant-z")

        # Graceful degradation: merged success stays True
        assert result.success is True
        # Partial-coverage event fired with the expected reason
        matching = [
            r for r in caplog.records
            if getattr(r, "event", "") == "opus_partial_coverage"
        ]
        assert len(matching) == 1
        rec = matching[0]
        assert getattr(rec, "reason", None) == "opus_call_failed_on_second_half"
        # The uncovered chunks are 8..15 (second half of 16 at mid=8)
        expected_uncovered = [8, 9, 10, 11, 12, 13, 14, 15]
        assert list(getattr(rec, "uncovered_chunk_indices")) == expected_uncovered
        assert getattr(rec, "uncovered_chunk_count") == 8
        # Filename leaves only a hash (S02)
        assert not hasattr(rec, "source_filename")  # raw name must NOT be logged
        assert getattr(rec, "source_filename_hash")  # hash must be present

    def test_first_half_failure_logs_partial_coverage(
        self, monkeypatch, caplog,
    ):
        """r1 failure (chunks 0-7), r2 success (chunks 8-15) fires
        opus_partial_coverage with uncovered_chunk_indices=[0..7]."""
        from contract_agent.data import pii_llm

        big_text = "x" * 40_000
        chunks = [{"text": big_text, "pages": [i]} for i in range(16)]

        call_num = [0]

        def fake_invoke(**kwargs):
            call_num[0] += 1
            if call_num[0] == 1:
                raise RuntimeError("first-half failed")
            return _mock_invoke_response({
                "pii_entities": [],
                "sensitivity_per_chunk": [
                    {"chunk_index": 0, "level": "PUBLIC", "reasoning": "x"},
                ],
                "document_type": "construction_contract",
                "is_valid_document": True,
                "languages_detected": [],
                "validation_reasoning": "second",
            })

        monkeypatch.setattr(pii_llm.llm_client, "invoke", fake_invoke)

        import logging
        caplog.set_level(logging.WARNING)
        result = analyze_document_with_opus(chunks, "half2.pdf", "tenant-q")

        assert result.success is True
        matching = [
            r for r in caplog.records
            if getattr(r, "event", "") == "opus_partial_coverage"
        ]
        assert len(matching) == 1
        rec = matching[0]
        assert getattr(rec, "reason", None) == "opus_call_failed_on_first_half"
        expected_uncovered = [0, 1, 2, 3, 4, 5, 6, 7]
        assert list(getattr(rec, "uncovered_chunk_indices")) == expected_uncovered

    def test_uncovered_chunks_still_indexed_with_default_sensitivity(
        self, monkeypatch,
    ):
        """Graceful degradation contract: uncovered chunks still get
        indexed — they just fall back to SENSITIVITY_DEFAULT=INTERNAL
        when looked up via get_sensitivity_for_chunk.

        This is the core F03 invariant: partial coverage is observability,
        not a hard failure. Chunks don't disappear — they just carry a
        safe default."""
        from contract_agent.data import pii_llm

        big_text = "x" * 40_000
        chunks = [{"text": big_text, "pages": [i]} for i in range(16)]

        call_num = [0]

        def fake_invoke(**kwargs):
            call_num[0] += 1
            if call_num[0] == 1:
                return _mock_invoke_response({
                    "pii_entities": [],
                    "sensitivity_per_chunk": [
                        {"chunk_index": 0, "level": "PUBLIC", "reasoning": "x"},
                    ],
                    "document_type": "construction_contract",
                    "is_valid_document": True,
                    "languages_detected": [],
                    "validation_reasoning": "first",
                })
            raise RuntimeError("second-half failed")

        monkeypatch.setattr(pii_llm.llm_client, "invoke", fake_invoke)

        result = analyze_document_with_opus(chunks, "partial.pdf", "tenant-q")

        # First-half classifications are present
        assert any(
            s["chunk_index"] == 0 and s["level"] == "PUBLIC"
            for s in result.sensitivity_per_chunk
        )
        # Uncovered chunks (8..15) fall back to INTERNAL via the getter
        for ci in range(8, 16):
            assert (
                get_sensitivity_for_chunk(result, ci) == SENSITIVITY_DEFAULT
            )

    def test_both_halves_success_emits_no_partial_coverage_event(
        self, monkeypatch, caplog,
    ):
        """TQ M02 negative path: when BOTH halves succeed the merge is
        full-coverage and ``opus_partial_coverage`` MUST NOT fire. The
        event exists to alarm operators on silent fallback-to-INTERNAL
        chunks; firing when no chunks fell back would be noise.

        NOTE: This test documents the "no partial coverage fires on
        full success" contract. It does NOT exercise the F03 mutation
        (drop ``success AND`` guard in trigger condition) because the
        (False OR False) expression equals False either way. The actual
        F03 mutation guard is
        test_both_halves_failure_emits_no_partial_coverage_event --
        that one asserts the event does NOT fire when both halves fail,
        which differentiates ``success AND (True OR True) = False`` from
        the mutated ``True OR True = True``.
        """
        from contract_agent.data import pii_llm

        big_text = "x" * 40_000
        chunks = [{"text": big_text, "pages": [i]} for i in range(16)]

        call_num = [0]

        def fake_invoke(**kwargs):
            call_num[0] += 1
            return _mock_invoke_response({
                "pii_entities": [],
                "sensitivity_per_chunk": [
                    {"chunk_index": 0, "level": "PUBLIC", "reasoning": "x"},
                ],
                "document_type": "construction_contract",
                "is_valid_document": True,
                "languages_detected": [],
                "validation_reasoning": f"half-{call_num[0]}",
            })

        monkeypatch.setattr(pii_llm.llm_client, "invoke", fake_invoke)

        import logging
        caplog.set_level(logging.WARNING)
        result = analyze_document_with_opus(chunks, "both_ok.pdf", "tenant-x")

        assert result.success is True
        # Critical invariant: no partial-coverage event when both halves
        # succeeded. Anything else is a noise regression.
        partial = [
            r for r in caplog.records
            if getattr(r, "event", "") == "opus_partial_coverage"
        ]
        assert partial == []

    def test_both_halves_failure_emits_no_partial_coverage_event(
        self, monkeypatch, caplog,
    ):
        """TQ M02 negative path: when BOTH halves fail, ``success`` is
        False overall and the partial-coverage condition
        ``success AND (not r1.success or not r2.success)`` evaluates to
        False. The event MUST NOT fire — a full failure is a different
        operator signal (the call already emits its own warning log).
        """
        from contract_agent.data import pii_llm

        big_text = "x" * 40_000
        chunks = [{"text": big_text, "pages": [i]} for i in range(16)]

        def fake_invoke(**kwargs):
            raise RuntimeError("both halves blown up")

        monkeypatch.setattr(pii_llm.llm_client, "invoke", fake_invoke)

        import logging
        caplog.set_level(logging.WARNING)
        result = analyze_document_with_opus(chunks, "both_fail.pdf", "tenant-y")

        # Both halves failed -> merged result is not successful
        assert result.success is False
        # Critical invariant: no partial-coverage event when nothing was
        # partially covered; the full-failure signal is elsewhere.
        partial = [
            r for r in caplog.records
            if getattr(r, "event", "") == "opus_partial_coverage"
        ]
        assert partial == []


class TestOpusSkipReasonField:
    """T01 (Cycle 2 audit fix): each skip test must assert the exact
    ``reason`` field on the structured opus_ingestion_skipped event so
    operators and downstream metric filters can distinguish
    hard_cap_exceeded from cannot_split_further."""

    def test_hard_cap_exceeded_emits_hard_cap_reason(
        self, monkeypatch, caplog,
    ):
        """Token estimate > _OPUS_INPUT_HARD_CAP_TOKENS => reason=
        hard_cap_exceeded."""
        from contract_agent.data import pii_llm

        huge_text = "x" * 40_000
        chunks = [{"text": huge_text, "pages": [i]} for i in range(100)]

        monkeypatch.setattr(
            pii_llm.llm_client, "invoke",
            lambda **kw: (_ for _ in ()).throw(
                AssertionError("invoke must not be called")
            ),
        )

        import logging
        caplog.set_level(logging.WARNING)
        analyze_document_with_opus(chunks, "huge.pdf", "tenant-a")

        skipped = [
            r for r in caplog.records
            if getattr(r, "event", "") == "opus_ingestion_skipped"
        ]
        assert len(skipped) == 1
        assert getattr(skipped[0], "reason", None) == "hard_cap_exceeded"

    def test_cannot_split_further_emits_cannot_split_reason(
        self, monkeypatch, caplog,
    ):
        """Single chunk above soft cap but below hard cap (or already
        at max recursion depth) => reason=cannot_split_further."""
        from contract_agent.data import pii_llm

        # One chunk of ~170K tokens — above soft (150K), below hard
        # (180K). len(chunks) < 2 so the guard cannot split and emits
        # cannot_split_further.
        # 170K tokens * 4 chars/token (EN) = 680K chars
        chunks = [{"text": "y" * 680_000, "pages": [1]}]

        monkeypatch.setattr(
            pii_llm.llm_client, "invoke",
            lambda **kw: (_ for _ in ()).throw(
                AssertionError("invoke must not be called")
            ),
        )

        import logging
        caplog.set_level(logging.WARNING)
        analyze_document_with_opus(chunks, "single-oversize.pdf", "tenant-a")

        skipped = [
            r for r in caplog.records
            if getattr(r, "event", "") == "opus_ingestion_skipped"
        ]
        assert len(skipped) == 1
        assert getattr(skipped[0], "reason", None) == "cannot_split_further"


class TestOpusBedrockReadTimeoutErrorHandling:
    """T02 (Cycle 2 audit fix): Bedrock raises
    ``botocore.exceptions.ReadTimeoutError`` on wire timeouts, not the
    Python builtin ``TimeoutError``. Previously these tests passed only
    because the blanket ``except Exception`` masked the wrong class —
    T02 makes the boundary test use the real Bedrock exception class
    so we catch future refactors that narrow the except clause."""

    @patch("contract_agent.data.pii_llm.llm_client")
    def test_bedrock_read_timeout_returns_failed_result(self, mock_llm):
        """A ReadTimeoutError propagating out of llm_client.invoke is
        caught by _invoke_opus_once's blanket except; success=False
        with a safe default result is returned."""
        from botocore.exceptions import ReadTimeoutError

        mock_llm.resolve_main_model.return_value = (
            "eu.anthropic.claude-opus-4-6-v1"
        )
        mock_llm.invoke.side_effect = ReadTimeoutError(
            endpoint_url="https://bedrock-runtime.eu-central-1.amazonaws.com",
        )

        result = analyze_document_with_opus(_sample_chunks(3), "big.pdf", "t1")

        assert result.success is False
        # "Read timeout" is the text of ReadTimeoutError.fmt; the
        # assertion is lowercase to survive any future rendering tweak.
        assert "timeout" in (result.error or "").lower()
        assert result.pii_entities == []
        assert result.sensitivity_per_chunk == []
        assert result.document_type == "other"
        # Fail-open: the document is still considered valid.
        assert result.is_valid_document is True


class TestOpusDepth2RecursionSkips:
    """T03 (Cycle 2 audit cleanup): if a chunk list after ONE halving
    still exceeds the soft cap, we are at depth=1 (>= _MAX_OPUS_SPLIT_
    DEPTH=1) and must skip with cannot_split_further rather than
    recurse infinitely. Verifies the recursion bound."""

    def test_depth_limit_hit_emits_cannot_split_reason(
        self, monkeypatch, caplog,
    ):
        """Craft chunks such that after halving, one half still contains
        a single oversized chunk that cannot be split further. That
        recursion level hits depth=1 and len(chunks)<2, emitting a
        cannot_split_further skip with depth>=1.

        Outer call: [huge(~155K tok), tiny(~1K tok)]
          - total ~156K tokens: above soft 150K, below hard 180K -> split
        Inner call A (first half): [huge]
          - len<2, depth=1 >= MAX_DEPTH(1), above soft -> cannot_split_further
        Inner call B (second half): [tiny]
          - under soft cap -> proceeds with a normal invoke
        """
        from contract_agent.data import pii_llm

        chunks = [
            {"text": "x" * 620_000, "pages": [0]},  # ~155K tokens EN
            {"text": "t" * 4_000, "pages": [1]},    # ~1K tokens EN
        ]

        call_count = [0]

        def fake_invoke(**kwargs):
            # Second half (tiny) invokes once; the first (huge) is skipped
            call_count[0] += 1
            return _mock_invoke_response(_valid_opus_response_json(1))

        monkeypatch.setattr(pii_llm.llm_client, "invoke", fake_invoke)

        import logging
        caplog.set_level(logging.WARNING)
        result = analyze_document_with_opus(chunks, "depth.pdf", "tenant-a")

        # The tiny half invoked; the huge half skipped
        assert call_count[0] == 1
        skipped = [
            r for r in caplog.records
            if getattr(r, "event", "") == "opus_ingestion_skipped"
        ]
        assert len(skipped) >= 1
        # cannot_split_further with depth>=1 is the recursion-limit signature
        assert any(
            getattr(r, "reason", None) == "cannot_split_further"
            and getattr(r, "depth", -1) >= 1
            for r in skipped
        )
        # Partial coverage: one half succeeded => graceful degradation
        assert result.success is True
        # opus_partial_coverage fires because the huge half's skip
        # propagates as success=False inside _analyze_with_guard's return
        partial = [
            r for r in caplog.records
            if getattr(r, "event", "") == "opus_partial_coverage"
        ]
        assert len(partial) == 1


class TestBedrockNoTimeoutPassExplicitNone:
    """T04 (Cycle 2 audit cleanup): explicitly pass timeout=None rather
    than omit the kwarg, so the contract ("no timeout argument given"
    vs "timeout explicitly None") stays self-documenting."""

    def _fake_streaming_body_local(self, payload):
        """Minimal fake Bedrock streaming body (local copy to avoid
        binding on test_llm_client helpers)."""
        import io, json as _json

        class _Body(io.BytesIO):
            pass

        return _Body(_json.dumps(payload).encode("utf-8"))

    def test_timeout_none_uses_legacy_shared_client(self, monkeypatch):
        """invoke(..., timeout=None) must NOT touch the per-timeout
        cache. Uses config.get_bedrock_client() for backward compat."""
        from contract_agent import config, llm_client

        monkeypatch.setattr(config, "LLM_PROVIDER", "bedrock")
        # Reset per-timeout cache
        monkeypatch.setattr(
            llm_client, "_BEDROCK_TIMEOUT_CLIENTS", {}, raising=True
        )

        fake_client = MagicMock()
        payload = {
            "id": "msg", "type": "message", "role": "assistant",
            "model": "eu.anthropic.claude-opus-4-6-v1",
            "content": [{"type": "text", "text": '{"ok": true}'}],
            "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        fake_client.invoke_model.return_value = {
            "body": self._fake_streaming_body_local(payload),
        }
        monkeypatch.setattr(
            config, "get_bedrock_client", lambda: fake_client
        )

        llm_client.invoke(
            model="eu.anthropic.claude-opus-4-6-v1",
            system="sys",
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=100,
            timeout=None,  # explicit
        )

        fake_client.invoke_model.assert_called_once()
        assert llm_client._BEDROCK_TIMEOUT_CLIENTS == {}


class TestOpusInputBoundaryConditions:
    """T05 (Cycle 2 audit cleanup): boundary tests exercise the edge of
    each cap using the F01 language-aware estimator.

    For pure EN text, char count for N tokens is ceil(N * 4)."""

    def test_exactly_at_soft_cap_does_not_trigger_split(
        self, monkeypatch,
    ):
        """N tokens == soft cap => single call, no split."""
        from contract_agent.data import pii_llm

        # System prompt adds some tokens; subtract a safety margin so
        # our crafted chunks stay at or just below the soft cap.
        sys_tokens = pii_llm._estimate_tokens(pii_llm._SYSTEM_PROMPT)
        # One chunk of (soft_cap - sys_tokens - 20) tokens of EN.
        payload_tokens = pii_llm._OPUS_INPUT_SOFT_CAP_TOKENS - sys_tokens - 20
        char_count = payload_tokens * 4  # EN divisor
        chunks = [{"text": "a" * char_count, "pages": [1]}]

        call_count = [0]

        def fake_invoke(**kwargs):
            call_count[0] += 1
            return _mock_invoke_response(_valid_opus_response_json(1))

        monkeypatch.setattr(pii_llm.llm_client, "invoke", fake_invoke)

        analyze_document_with_opus(chunks, "boundary.pdf", "tenant-a")
        # Under the soft cap -> exactly one invoke
        assert call_count[0] == 1

    def test_just_above_soft_cap_triggers_split(self, monkeypatch):
        """Soft cap + delta => split into halves.

        We need total EN tokens > 150_000 but <= 180_000. At EN divisor
        4, that means ~600_000 to 720_000 total chars. Use 4 chunks of
        ~170K chars each = 680K chars => ~170K tokens (above soft,
        below hard).
        """
        from contract_agent.data import pii_llm

        chunks = [{"text": "a" * 170_000, "pages": [i]} for i in range(4)]

        call_count = [0]

        def fake_invoke(**kwargs):
            call_count[0] += 1
            return _mock_invoke_response({
                "pii_entities": [],
                "sensitivity_per_chunk": [],
                "document_type": "other",
                "is_valid_document": True,
                "languages_detected": [],
                "validation_reasoning": "ok",
            })

        monkeypatch.setattr(pii_llm.llm_client, "invoke", fake_invoke)

        analyze_document_with_opus(chunks, "over-soft.pdf", "tenant-a")
        # Split path hit -> 2 invokes
        assert call_count[0] == 2

    def test_just_above_hard_cap_triggers_skip(self, monkeypatch, caplog):
        """Hard cap + delta => skip with hard_cap_exceeded reason."""
        from contract_agent.data import pii_llm

        # 4 chunks totalling well above 180K tokens to trip the hard cap
        # in a single shot (>1M tokens total).
        huge_text = "x" * 1_000_000  # ~250K tokens each EN
        chunks = [{"text": huge_text, "pages": [i]} for i in range(4)]

        monkeypatch.setattr(
            pii_llm.llm_client, "invoke",
            lambda **kw: (_ for _ in ()).throw(
                AssertionError("invoke must not be called")
            ),
        )

        import logging
        caplog.set_level(logging.WARNING)
        analyze_document_with_opus(chunks, "over-hard.pdf", "tenant-a")

        skipped = [
            r for r in caplog.records
            if getattr(r, "event", "") == "opus_ingestion_skipped"
        ]
        assert len(skipped) >= 1
        assert any(
            getattr(r, "reason", None) == "hard_cap_exceeded" for r in skipped
        )


class TestSkipLogFilenameIsHashed:
    """S02 (Cycle 2 audit cleanup): filenames can contain PII (contract
    party names, project codes, author initials). The skip log event
    must carry only the first-16-hex of SHA-256(filename), not the raw
    name. Deterministic per-name for operator correlation."""

    def test_raw_filename_not_in_log_record(self, monkeypatch, caplog):
        """The raw source filename MUST NOT appear on the log record."""
        from contract_agent.data import pii_llm

        huge_text = "x" * 40_000
        chunks = [{"text": huge_text, "pages": [i]} for i in range(100)]
        monkeypatch.setattr(
            pii_llm.llm_client, "invoke",
            lambda **kw: (_ for _ in ()).throw(
                AssertionError("invoke must not be called")
            ),
        )

        import logging
        caplog.set_level(logging.WARNING)
        sensitive_name = "Acme_Corp_CEO_John_Doe_Contract_2026.pdf"
        analyze_document_with_opus(chunks, sensitive_name, "tenant-a")

        skipped = [
            r for r in caplog.records
            if getattr(r, "event", "") == "opus_ingestion_skipped"
        ]
        assert len(skipped) == 1
        rec = skipped[0]
        # The deprecated source_filename field must NOT be present
        assert not hasattr(rec, "source_filename")
        # The hash field IS present and is a hex string (no raw name chars)
        h = getattr(rec, "source_filename_hash", None)
        assert h is not None
        assert all(c in "0123456789abcdef" for c in h)
        assert len(h) == 16
        # Hash is deterministic
        import hashlib
        expected = hashlib.sha256(
            sensitive_name.encode("utf-8")
        ).hexdigest()[:16]
        assert h == expected

    def test_hash_function_empty_filename_returns_empty(self):
        """Defensive: empty filename should hash to empty, not crash."""
        from contract_agent.data.pii_llm import _hash_filename

        assert _hash_filename("") == ""
