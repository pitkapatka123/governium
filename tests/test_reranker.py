"""
Tests for contract_agent/data/reranker.py — LLM-based search result reranker.

Run from project root:
    python -m pytest tests/test_reranker.py -v

What these tests verify:
    - _build_rerank_prompt does not raise KeyError (the pre-existing P0 bug
      where unescaped JSON braces in _RERANK_BASE caused str.format() to
      interpret them as variable placeholders)
    - _build_rerank_prompt output contains literal JSON example syntax
      (proves the doubled braces correctly produce literal braces)
    - rerank_results returns scored results (not all UNVERIFIED) when the
      LLM returns a valid reranker response — i.e. the reranker actually
      works end-to-end when the prompt formats correctly
"""

import json
import pytest
from unittest.mock import patch, MagicMock

from contract_agent.data.reranker import (
    _build_rerank_prompt,
    _sanitize_input,
    _CROSS_CHECK_BASE,
    check_cross_contradictions,
    rerank_results,
)


# =============================================================
# _build_rerank_prompt — format-string correctness
# =============================================================


def test_build_rerank_prompt_does_not_raise():
    """_build_rerank_prompt must not raise on any input.

    This is the test that would have caught the P0 bug where unescaped
    JSON braces in _RERANK_BASE caused KeyError: '\\n  "scores"' when
    str.format(context=ctx) was called.
    """
    # With context
    result = _build_rerank_prompt("test context")
    assert isinstance(result, str)
    assert "test context" in result

    # Without context (empty string default)
    result_empty = _build_rerank_prompt()
    assert isinstance(result_empty, str)

    # With empty string explicitly
    result_explicit = _build_rerank_prompt("")
    assert isinstance(result_explicit, str)


def test_build_rerank_prompt_contains_json_example():
    """The rendered prompt must contain literal JSON example syntax.

    The doubled braces {{...}} in the template should produce literal
    braces in the output, so the LLM sees a valid JSON example.
    """
    result = _build_rerank_prompt("any context")

    # The JSON example must appear literally in the output
    assert '{"index": 0' in result, (
        "Literal JSON example should appear in rendered prompt"
    )
    assert '"scores"' in result
    assert '"contradictions"' in result
    assert '"relevance": "RELEVANT"' in result
    assert '"chunks": [0, 2]' in result


def test_build_rerank_prompt_no_unresolved_placeholders():
    """The rendered prompt must not contain unresolved format placeholders."""
    result = _build_rerank_prompt("test")
    # {context} should be resolved, not left as a literal placeholder
    assert "{context}" not in result


# =============================================================
# rerank_results — end-to-end with mocked LLM
# =============================================================


def _mock_reranker_llm_response(scores_json: dict) -> dict:
    """Build a fake llm_client.invoke() response for the reranker.

    Matches the Anthropic Messages API wire format that llm_client.invoke()
    returns under both providers.
    """
    return {
        "id": "msg_rerank_test",
        "type": "message",
        "role": "assistant",
        "model": "eu.anthropic.claude-sonnet-4-6",
        "content": [{"type": "text", "text": json.dumps(scores_json)}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 50, "output_tokens": 100},
    }


def test_rerank_results_returns_scored_results_not_unverified():
    """When the LLM returns a valid reranker response, results must be
    scored (RELEVANT/PARTIAL), NOT all tagged UNVERIFIED.

    This proves the reranker works end-to-end: the prompt formats
    correctly (no KeyError), the LLM call succeeds, and the JSON
    response is parsed to produce filtered, scored results.
    """
    fake_results = [
        {"text": "Clause 8.1 sets the completion deadline.", "source": "contract.pdf"},
        {"text": "The weather was sunny.", "source": "notes.pdf"},
    ]

    llm_response_payload = {
        "scores": [
            {"index": 0, "relevance": "RELEVANT", "reason": "Directly about deadlines"},
            {"index": 1, "relevance": "IRRELEVANT", "reason": "Not related to query"},
        ],
        "contradictions": [],
    }

    with patch("contract_agent.data.reranker.llm_client") as mock_llm:
        mock_llm.resolve_classifier_model.return_value = "eu.anthropic.claude-sonnet-4-6"
        mock_llm.invoke.return_value = _mock_reranker_llm_response(llm_response_payload)

        output = rerank_results("What is the completion deadline?", fake_results, "test project")

    # The reranker should have kept only the RELEVANT result
    assert len(output["results"]) == 1
    assert output["results"][0]["llm_relevance"] == "RELEVANT"
    assert output["results"][0]["text"] == "Clause 8.1 sets the completion deadline."
    assert output["results"][0]["source"] == "contract.pdf"

    # Crucially: NOT UNVERIFIED — the reranker actually worked
    for r in output["results"]:
        assert r["llm_relevance"] != "UNVERIFIED", (
            "Result should be scored by the reranker, not fallback UNVERIFIED"
        )

    # Contradictions passed through
    assert output["contradictions"] == []

    # Verify llm_client.invoke was actually called (not short-circuited)
    mock_llm.invoke.assert_called_once()


# =============================================================
# _sanitize_input — type coercion coverage
# =============================================================


@pytest.mark.parametrize("input_val,expected", [
    (None, ""),
    (42, "42"),
    ([1, 2], "[1, 2]"),
    ("normal text", "normal text"),
])
def test_sanitize_input_coerces_non_string(input_val, expected):
    """_sanitize_input must handle None, int, list without raising."""
    result = _sanitize_input(input_val)
    assert result == expected


# =============================================================
# _CROSS_CHECK_BASE — format-string correctness
# =============================================================


def test_build_cross_check_prompt_does_not_raise():
    """_CROSS_CHECK_BASE must format without KeyError, same class
    of bug that _RERANK_BASE had before commit 5e763ab."""
    result = _CROSS_CHECK_BASE.format(context="test context")
    assert isinstance(result, str)
    assert "contradictions" in result


# =============================================================
# check_cross_contradictions — end-to-end with mocked LLM
# =============================================================


def test_check_cross_contradictions_parses_llm_response():
    """check_cross_contradictions must call the LLM and parse the response,
    not silently return empty on every call."""
    mock_response = {
        "content": [{"type": "text", "text": json.dumps({
            "contradictions": [
                {"chunks": [0, 1], "description": "Test contradiction"}
            ],
            "scope_warning": False,
        })}],
        "stop_reason": "end_turn",
    }

    search_rounds = [
        ("query 1", [{"source": "doc1.pdf", "text": "Clause A says X", "llm_relevance": "RELEVANT"}]),
        ("query 2", [{"source": "doc2.pdf", "text": "Clause B says Y", "llm_relevance": "RELEVANT"}]),
    ]

    with patch("contract_agent.data.reranker.llm_client") as mock_llm:
        mock_llm.invoke.return_value = mock_response
        mock_llm.resolve_classifier_model.return_value = "test-model"

        result = check_cross_contradictions(search_rounds, project_context="test project")

    assert "contradictions" in result
    assert len(result["contradictions"]) == 1
    assert result["contradictions"][0]["description"] == "Test contradiction"
    assert mock_llm.invoke.call_count == 1


def test_check_cross_contradictions_failure_returns_empty():
    """When the LLM call fails, check_cross_contradictions must return
    empty contradictions, not raise."""
    search_rounds = [
        ("q1", [{"source": "a.pdf", "text": "X"}]),
        ("q2", [{"source": "b.pdf", "text": "Y"}]),
    ]

    with patch("contract_agent.data.reranker.llm_client") as mock_llm:
        mock_llm.invoke.side_effect = Exception("LLM down")
        mock_llm.resolve_classifier_model.return_value = "test-model"

        result = check_cross_contradictions(search_rounds, project_context="test")

    assert result == {"contradictions": [], "scope_warning": False}
