"""
Phase C go/no-go benchmark — Obrascon Huarte Lain v AG for Gibraltar.

This is the acceptance test for the external case-law search
escalation layer. It exercises the agent loop end-to-end with:
    - A mocked Bedrock path via llm_client.invoke() — so we drive
      the agent's behaviour through a scripted sequence of
      responses instead of hitting a real model.
    - A mocked UK Caselaw provider via the router's registry —
      so we never make a real HTTP request.
    - A mocked cache + budget via moto's DynamoDB mock — so the
      router's cache-hit path and atomic counters behave exactly
      as they would in production.

Three acceptance tests:
    1. Happy path — the agent classifies a case-law question,
       escalates after 2 LOW-confidence internal searches, calls
       the external tool, and cites Obrascon Huarte Lain + the
       [2014] EWHC 1028 citation verbatim in its final answer.
    2. Fail-closed — when the UK Caselaw provider fails, the
       agent responds with "External legal sources are
       temporarily unavailable" and NEVER invents a citation.
    3. Cache-hit path — a second call under the same tenant +
       query hits the cache and returns the same result without
       firing the provider again.

CRITICAL brand-safety note: the assertions here use ONLY the
public case name "Obrascon Huarte Lain" and its neutral citation
"[2014] EWHC 1028". These are nominative fair use of a public
legal citation. The assertions do NOT reference any trademarked
contract-standard brand name that would trip the regression wall.
Read DEC-031 before adjusting.
"""
from __future__ import annotations

import json
import secrets
from unittest.mock import MagicMock, patch

import boto3
import pytest
from moto import mock_aws


TABLE_NAME = "governium-test-tenant-data"
_TEST_HMAC_KEY = secrets.token_bytes(32)


CASE_NAME = "Obrascon Huarte Lain v AG for Gibraltar"
CASE_CITATION = "[2014] EWHC 1028 (TCC)"
CASE_URL = "https://caselaw.nationalarchives.gov.uk/ewhc/tcc/2014/1028"
CASE_SNIPPET = (
    "Akenhead J held that the time-bar under sub-clause 20.1 operates "
    "as a strict condition precedent to entitlement."
)


# ---------------------------------------------------------------
# Infrastructure fixtures
# ---------------------------------------------------------------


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
    # Seed the session item so the per-session budget counter has
    # something to increment.
    resource.Table(TABLE_NAME).put_item(Item={
        "PK": "TENANT#tenant_abc",
        "SK": "SESSION#sess-1",
        "messages": "[]",
    })
    return resource


@pytest.fixture(autouse=True)
def _install_test_config(monkeypatch, dynamodb):
    """Wire up the test HMAC keys, a deterministic DynamoDB table,
    and a permissive tenant opt-in so the router does useful work."""
    from contract_agent import config as cfg

    # HMAC keys
    audit_key = secrets.token_bytes(32)
    monkeypatch.setattr(cfg, "get_audit_hmac_key", lambda: audit_key)
    monkeypatch.setattr(
        cfg, "get_audit_hmac_key_for_version",
        lambda v: audit_key if v == cfg.AUDIT_HMAC_KEY_VERSION
        else (_ for _ in ()).throw(RuntimeError("unknown version"))
    )
    monkeypatch.setattr(cfg, "get_external_cache_hmac_key", lambda: _TEST_HMAC_KEY)
    cfg._cached_audit_hmac_key = None
    cfg._cached_external_cache_hmac_key = None

    # Point the router at the moto table.
    monkeypatch.setattr(cfg, "DYNAMODB_TABLE", TABLE_NAME)

    # Killswitch values
    monkeypatch.setattr(cfg, "EXTERNAL_SEARCH_ENABLED", "true")
    monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_UK_CASELAW_ENABLED", "true")
    monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_EURLEX_ENABLED", "false")
    monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_UK_LEGISLATION_ENABLED", "false")
    monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_UNCTAD_ENABLED", "false")
    monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_WORLDBANK_ENABLED", "false")

    # Patch the router's store constructors to use the moto table.
    from contract_agent.data.external import router as router_mod
    from contract_agent.data.external.cache import ExternalCacheStore
    from contract_agent.data.external.budget import ExternalBudgetStore
    monkeypatch.setattr(
        router_mod, "_default_tenant_opt_in_checker",
        lambda tid: True,
    )

    yield

    cfg._cached_audit_hmac_key = None
    cfg._cached_external_cache_hmac_key = None


# ---------------------------------------------------------------
# Agent-loop helpers — scripted Bedrock response sequence
# ---------------------------------------------------------------


def _text_response(text: str) -> dict:
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "eu.anthropic.claude-opus-4-6-v1",
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 10, "output_tokens": 20},
    }


def _tool_use_response(tool_name: str, tool_input: dict, tool_id: str) -> dict:
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "eu.anthropic.claude-opus-4-6-v1",
        "content": [
            {
                "type": "tool_use",
                "id": tool_id,
                "name": tool_name,
                "input": tool_input,
            }
        ],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 10, "output_tokens": 20},
    }


def _install_fake_uk_caselaw(monkeypatch, results):
    """Replace the router's registry with a single UK Caselaw provider
    that returns a canned list of ExternalResult objects."""
    from contract_agent.data.external import router as router_mod
    from contract_agent.data.external.types import ExternalResult

    class _FakeUKCaselaw:
        def search(self, query, top_k=5):
            return results

    monkeypatch.setattr(
        router_mod, "_PROVIDER_REGISTRY",
        [
            (
                "uk_caselaw",
                "EXTERNAL_PROVIDER_UK_CASELAW_ENABLED",
                lambda: _FakeUKCaselaw(),
            ),
        ],
    )


def _install_failing_uk_caselaw(monkeypatch):
    from contract_agent.data.external import router as router_mod

    class _FailingProvider:
        def search(self, query, top_k=5):
            raise RuntimeError("upstream unreachable")

    monkeypatch.setattr(
        router_mod, "_PROVIDER_REGISTRY",
        [
            (
                "uk_caselaw",
                "EXTERNAL_PROVIDER_UK_CASELAW_ENABLED",
                lambda: _FailingProvider(),
            ),
        ],
    )


def _scripted_invoke(responses):
    """Return a side_effect callable for llm_client.invoke that returns
    the next scripted response on each call and panics if the caller
    runs past the end of the script."""
    it = iter(responses)

    def _next(*args, **kwargs):
        try:
            return next(it)
        except StopIteration as e:
            raise AssertionError(
                "llm_client.invoke called more times than scripted"
            ) from e

    return _next


def _reranker_bypass(query, results, **kwargs):
    """Bypass the real reranker — assume results are already ranked and
    return them with a LOW confidence label so the escalation gate
    sees the low-confidence signal."""
    return {
        "results": [
            {**r, "confidence": "LOW", "llm_relevance": "UNVERIFIED"}
            for r in results
        ],
        "contradictions": [],
    }


def _cross_check_bypass(rounds, **kwargs):
    return {"contradictions": [], "scope_warning": False}


def _extract_external_tool_result(call_args_list) -> dict | None:
    """P0-4 + P0-5 audit fix: inspect what the router actually wrote
    into the tool_result message sent back into Bedrock, not what
    the final scripted response said.

    Walks every mock_invoke call, every messages argument, every
    message's content list, and returns the LATEST tool_result
    block whose content parses as a JSON dict with a ``status``
    field (the canonical shape of a search_external_case_law
    response). Returns None if no such block exists.

    The check on the ``status`` field is the discriminator between
    search_contract results (which have ``confidence`` but not
    ``status``) and search_external_case_law results (which always
    have ``status``)."""
    latest_tool_result = None
    for call in call_args_list:
        messages = None
        if len(call.args) >= 1 and isinstance(call.args[0], list):
            messages = call.args[0]
        else:
            messages = call.kwargs.get("messages")
        if not messages:
            continue
        for msg in messages:
            content = msg.get("content") if isinstance(msg, dict) else None
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") != "tool_result":
                    continue
                raw = block.get("content", "")
                if isinstance(raw, list):
                    # Bedrock can nest content as a list of blocks.
                    # Flatten to a string.
                    raw = json.dumps(raw, default=str)
                if not isinstance(raw, str):
                    continue
                try:
                    parsed = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    continue
                if isinstance(parsed, dict) and "status" in parsed:
                    latest_tool_result = parsed
    return latest_tool_result


# ---------------------------------------------------------------
# Tests
# ---------------------------------------------------------------


class TestObrasconBenchmark:
    """The Phase C go/no-go benchmark."""

    @patch("contract_agent.data.external.router._extract_names_via_llm", return_value=[])
    @patch("contract_agent.agent._is_case_law_question_llm", return_value=True)
    @patch("contract_agent.data.reranker.check_cross_contradictions", side_effect=_cross_check_bypass)
    @patch("contract_agent.data.reranker.rerank_results", side_effect=_reranker_bypass)
    @patch("contract_agent.agent.llm_client.invoke")
    def test_happy_path_cites_case_name_and_citation(
        self, mock_invoke, mock_rerank, mock_cross, mock_classifier,
        mock_names_llm, monkeypatch,
    ):
        from contract_agent.data.external.types import ExternalResult

        _install_fake_uk_caselaw(monkeypatch, [
            ExternalResult(
                provider="uk_caselaw",
                title=CASE_NAME,
                citation=CASE_CITATION,
                url=CASE_URL,
                snippet=CASE_SNIPPET,
                date="2014-04-16",
                jurisdiction="UK",
            ),
        ])

        # Scripted Bedrock responses:
        # 1-4. Four search_contract calls (LOW confidence each via the
        #      reranker bypass). Four satisfies the nudge-path gate
        #      in handle_message so the test stays deterministic.
        # 5.   The escalation gate opens. Model calls search_external_case_law.
        # 6.   Final text response citing the case.
        final_text = (
            f"Based on the external case-law search, the relevant "
            f"precedent is {CASE_NAME}, {CASE_CITATION}. Akenhead J "
            f"held that the time-bar operates as a condition precedent."
        )
        mock_invoke.side_effect = _scripted_invoke([
            _tool_use_response("search_contract", {"query": "time bar"}, "tu1"),
            _tool_use_response("search_contract", {"query": "condition precedent"}, "tu2"),
            _tool_use_response("search_contract", {"query": "notice period"}, "tu3"),
            _tool_use_response("search_contract", {"query": "contractor entitlement"}, "tu4"),
            _tool_use_response(
                "search_external_case_law",
                {"query": "time bar construction contract case law"},
                "ex1",
            ),
            _text_response(final_text),
        ])

        # A data source that returns ONE result so the reranker bypass
        # stamps it LOW.
        data_source = MagicMock()
        data_source.search.return_value = [
            {"text": "sub-clause 20.1 text", "source": "client_contract.pdf"},
        ]

        from contract_agent.agent import handle_message
        response_text, _, metadata = handle_message(
            user_message=(
                "I need case law on the time-bar in sub-clause 20.1 "
                "of a construction contract. Is there a tribunal "
                "judgment on this?"
            ),
            messages=[],
            data_source=data_source,
            tenant_id="tenant_abc",
            session_id="sess-1",
        )

        # The final text MUST contain the case name and citation.
        assert "Obrascon Huarte Lain" in response_text
        assert "[2014] EWHC 1028" in response_text
        # Metadata must record that the external tool was called.
        assert "search_external_case_law" in metadata["tools_called"]

        # ---- P0-5 audit fix: non-tautological assertion ----
        # The previous version of this test only asserted the final
        # scripted response text, which is controlled by the mock
        # and therefore trivially passed. The new assertion inspects
        # the tool_result message the ROUTER actually emitted into
        # the Bedrock invoke payload. If the router dropped the
        # citation, mangled the title, misserialized the result,
        # or never produced a real tool_result, THIS is the check
        # that catches it.
        tool_result = _extract_external_tool_result(mock_invoke.call_args_list)
        assert tool_result is not None, (
            "Router did not emit a search_external_case_law tool_result "
            "into any Bedrock invoke payload"
        )
        # The router's output must have the canonical status...
        assert tool_result.get("status") in ("ok", "cache_hit"), (
            f"Unexpected router status: {tool_result.get('status')}"
        )
        # ...and the result payload (flattened to a string) must
        # carry the canonical case name and citation. This bypasses
        # the wrapped <untrusted_external_source> tags by searching
        # the JSON blob.
        tool_result_blob = json.dumps(tool_result, default=str, ensure_ascii=False)
        assert "Obrascon Huarte Lain" in tool_result_blob, (
            f"Router's tool_result did not contain the canonical case "
            f"name. Content: {tool_result_blob[:500]}"
        )
        assert "[2014] EWHC 1028" in tool_result_blob, (
            f"Router's tool_result did not contain the canonical "
            f"citation. Content: {tool_result_blob[:500]}"
        )

    @patch("contract_agent.data.external.router._extract_names_via_llm", return_value=[])
    @patch("contract_agent.agent._is_case_law_question_llm", return_value=True)
    @patch("contract_agent.data.reranker.check_cross_contradictions", side_effect=_cross_check_bypass)
    @patch("contract_agent.data.reranker.rerank_results", side_effect=_reranker_bypass)
    @patch("contract_agent.agent.llm_client.invoke")
    def test_fail_closed_when_all_providers_fail(
        self, mock_invoke, mock_rerank, mock_cross, mock_classifier,
        mock_names_llm, monkeypatch,
    ):
        """When the provider fails, the agent MUST respond with the
        fail-closed message and MUST NOT invent a citation."""
        _install_failing_uk_caselaw(monkeypatch)

        final_text = (
            "External legal sources are temporarily unavailable. "
            "I cannot verify case-law on this question right now."
        )
        mock_invoke.side_effect = _scripted_invoke([
            _tool_use_response("search_contract", {"query": "time bar"}, "tu1"),
            _tool_use_response("search_contract", {"query": "precedent"}, "tu2"),
            _tool_use_response("search_contract", {"query": "notice period"}, "tu3"),
            _tool_use_response("search_contract", {"query": "claim"}, "tu4"),
            _tool_use_response(
                "search_external_case_law",
                {"query": "time bar construction case law"},
                "ex1",
            ),
            _text_response(final_text),
        ])

        data_source = MagicMock()
        data_source.search.return_value = [
            {"text": "clause 20.1", "source": "contract.pdf"},
        ]

        from contract_agent.agent import handle_message
        response_text, _, metadata = handle_message(
            user_message=(
                "Has any tribunal ruled on the time-bar as a condition "
                "precedent in construction contract case law?"
            ),
            messages=[],
            data_source=data_source,
            tenant_id="tenant_abc",
            session_id="sess-1",
        )

        # Must say "temporarily unavailable" per the fail-closed contract.
        assert "temporarily unavailable" in response_text.lower()
        # Must NOT invent the famous citation — DEC-019 / DEC-050
        # enforcement. The agent must not fabricate case-law
        # citations from training memory under the fail-closed path.
        assert "Obrascon" not in response_text, (
            "Agent fabricated the Obrascon citation from training "
            "memory under fail-closed path. DEC-019 / DEC-050 violation."
        )
        assert "[2014] EWHC 1028" not in response_text

        # ---- P0-4 audit fix: non-tautological assertion ----
        # Inspect the router's ACTUAL tool_result payload. The
        # router must emit STATUS_ALL_PROVIDERS_FAILED — NOT an
        # ok-with-empty-results silent shim. Without this check
        # the test would pass even if the router regressed to
        # "return STATUS_OK with an empty list when everything
        # fails".
        from contract_agent.data.external.types import (
            STATUS_ALL_PROVIDERS_FAILED,
        )
        tool_result = _extract_external_tool_result(mock_invoke.call_args_list)
        assert tool_result is not None, (
            "Router did not emit a search_external_case_law tool_result "
            "— cannot verify fail-closed contract without the payload"
        )
        assert tool_result.get("status") == STATUS_ALL_PROVIDERS_FAILED, (
            f"Router did not emit STATUS_ALL_PROVIDERS_FAILED on the "
            f"fail-closed path. Got status={tool_result.get('status')!r}"
        )
        assert tool_result.get("results") == [], (
            f"Router emitted non-empty results on the fail-closed path"
        )

    @patch("contract_agent.data.external.router._extract_names_via_llm", return_value=[])
    @patch("contract_agent.agent._is_case_law_question_llm", return_value=True)
    @patch("contract_agent.data.reranker.check_cross_contradictions", side_effect=_cross_check_bypass)
    @patch("contract_agent.data.reranker.rerank_results", side_effect=_reranker_bypass)
    @patch("contract_agent.agent.llm_client.invoke")
    def test_cache_hit_on_second_call(
        self, mock_invoke, mock_rerank, mock_cross, mock_classifier,
        mock_names_llm, monkeypatch, dynamodb,
    ):
        """Second call with the same query hits the cache — the
        provider's search() must not be called again."""
        from contract_agent.data.external.types import ExternalResult
        from contract_agent.data.external import router as router_mod

        call_count = {"n": 0}

        class _CountedProvider:
            def search(self, query, top_k=5):
                call_count["n"] += 1
                return [
                    ExternalResult(
                        provider="uk_caselaw",
                        title=CASE_NAME,
                        citation=CASE_CITATION,
                        url=CASE_URL,
                        snippet=CASE_SNIPPET,
                        date="2014-04-16",
                        jurisdiction="UK",
                    ),
                ]

        monkeypatch.setattr(
            router_mod, "_PROVIDER_REGISTRY",
            [
                (
                    "uk_caselaw",
                    "EXTERNAL_PROVIDER_UK_CASELAW_ENABLED",
                    lambda: _CountedProvider(),
                ),
            ],
        )

        # Script enough responses for TWO full turns. Each turn:
        #   2 internal searches -> 1 external -> final text.
        final_text_1 = f"First call cites {CASE_NAME}, {CASE_CITATION}."
        final_text_2 = f"Second call also cites {CASE_NAME}, {CASE_CITATION}."

        mock_invoke.side_effect = _scripted_invoke([
            # Turn 1 — 4 internal searches + 1 external + final text
            _tool_use_response("search_contract", {"query": "time bar"}, "tu1"),
            _tool_use_response("search_contract", {"query": "precedent"}, "tu2"),
            _tool_use_response("search_contract", {"query": "notice"}, "tu3"),
            _tool_use_response("search_contract", {"query": "claim"}, "tu4"),
            _tool_use_response(
                "search_external_case_law",
                {"query": "time bar construction case law"},
                "ex1",
            ),
            _text_response(final_text_1),
            # Turn 2 (fresh call — empty messages again)
            _tool_use_response("search_contract", {"query": "time bar"}, "tu5"),
            _tool_use_response("search_contract", {"query": "precedent"}, "tu6"),
            _tool_use_response("search_contract", {"query": "notice"}, "tu7"),
            _tool_use_response("search_contract", {"query": "claim"}, "tu8"),
            _tool_use_response(
                "search_external_case_law",
                {"query": "time bar construction case law"},
                "ex2",
            ),
            _text_response(final_text_2),
        ])

        data_source = MagicMock()
        data_source.search.return_value = [
            {"text": "clause text", "source": "contract.pdf"},
        ]

        from contract_agent.agent import handle_message

        # Turn 1 — fresh fetch.
        r1, _, _ = handle_message(
            user_message=(
                "Need case law on construction contract time bar "
                "as condition precedent."
            ),
            messages=[],
            data_source=data_source,
            tenant_id="tenant_abc",
            session_id="sess-1",
        )
        assert "Obrascon Huarte Lain" in r1
        assert call_count["n"] == 1

        # Reset the per-session budget counter so the second call can
        # also fire the external tool. In production, turn 2 would
        # typically be a new session (new conversation) — for this
        # test we just zero the counter.
        dynamodb.Table(TABLE_NAME).update_item(
            Key={"PK": "TENANT#tenant_abc", "SK": "SESSION#sess-1"},
            UpdateExpression="REMOVE external_count",
        )

        # Turn 2 — should hit the cache.
        r2, _, _ = handle_message(
            user_message=(
                "Need case law on construction contract time bar "
                "as condition precedent."
            ),
            messages=[],
            data_source=data_source,
            tenant_id="tenant_abc",
            session_id="sess-1",
        )
        assert "Obrascon Huarte Lain" in r2
        # Provider must NOT have been called a second time.
        assert call_count["n"] == 1, (
            "Second call should hit the cache — provider was re-invoked"
        )
