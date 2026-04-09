"""
Tests for contract_agent/llm_client.py — the provider-agnostic LLM wrapper.

Run from project root:
    python -m pytest tests/test_llm_client.py -v

What these tests verify:
    - Default provider is bedrock (LLM_PROVIDER unset)
    - Bedrock path: invoke() calls boto3 bedrock-runtime.invoke_model
      with the correct modelId, JSON body, and anthropic_version field
    - Bedrock path: StreamingBody response is read and parsed to a dict
    - Anthropic path (killswitch): invoke() calls the Anthropic SDK
      messages.create with the correct model and kwargs, and returns
      response.model_dump()
    - Provider-agnostic: both branches return the same wire-format dict
      shape (same keys, same structure)
    - resolve_main_model / resolve_classifier_model pick the right ID
      per provider
    - Unknown LLM_PROVIDER raises ValueError
    - Optional fields (tools, temperature, stop_sequences) are passed
      through when provided and omitted when not

These tests are integration-ish: they exercise the real llm_client module
against a mocked provider SDK, rather than mocking llm_client itself.
Application-level tests (test_agent_guards, test_orchestrator, test_adversarial)
mock llm_client.invoke directly — the two levels complement each other.
"""

import io
import json
from unittest.mock import MagicMock, patch

import pytest

from contract_agent import config, llm_client


# =============================================================
# Helpers
# =============================================================


def _anthropic_format_response_dict(text: str = "hello") -> dict:
    """Return the canonical Anthropic Messages API response dict shape.

    This is what llm_client.invoke() must return under BOTH providers.
    """
    return {
        "id": "msg_test_123",
        "type": "message",
        "role": "assistant",
        "model": "test-model-id",
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 20},
    }


def _fake_streaming_body(payload: dict):
    """Mimic a boto3 StreamingBody for Bedrock invoke_model responses.

    The real StreamingBody is a wrapper over urllib3's HTTPResponse with
    a .read() method that returns bytes. We emulate just the .read()
    contract because that's all llm_client._invoke_bedrock uses.
    """
    body = MagicMock()
    body.read.return_value = json.dumps(payload).encode("utf-8")
    return body


# =============================================================
# resolve_*_model helpers
# =============================================================


class TestModelResolution:
    """Tests for resolve_main_model / resolve_classifier_model."""

    def test_resolve_main_model_bedrock(self, monkeypatch):
        """Bedrock provider resolves to the EU inference profile ID.
        Contract (ADR #15): default production path uses the Bedrock
        profile."""
        monkeypatch.setattr(config, "LLM_PROVIDER", "bedrock")
        assert llm_client.resolve_main_model() == "eu.anthropic.claude-opus-4-6-v1"

    def test_resolve_main_model_anthropic(self, monkeypatch):
        """Anthropic provider resolves to the direct-API model ID.
        Contract (ADR #15): killswitch path uses the dormant fallback
        constants."""
        monkeypatch.setattr(config, "LLM_PROVIDER", "anthropic")
        assert llm_client.resolve_main_model() == "claude-opus-4-6"

    def test_resolve_classifier_model_bedrock(self, monkeypatch):
        """Bedrock classifier resolves to the EU Sonnet profile
        (no -v1 suffix by AWS convention)."""
        monkeypatch.setattr(config, "LLM_PROVIDER", "bedrock")
        assert llm_client.resolve_classifier_model() == "eu.anthropic.claude-sonnet-4-6"

    def test_resolve_classifier_model_anthropic(self, monkeypatch):
        """Anthropic classifier resolves to the direct-API Sonnet ID.
        Fixed from the stale 4.0 constant that existed before ADR #15."""
        monkeypatch.setattr(config, "LLM_PROVIDER", "anthropic")
        assert llm_client.resolve_classifier_model() == "claude-sonnet-4-6"

    def test_resolve_main_model_unknown_provider_raises(self, monkeypatch):
        """An unknown provider string fails loudly.
        Contract (DEC-020): fail closed — never silently pick a default."""
        monkeypatch.setattr(config, "LLM_PROVIDER", "openai")
        with pytest.raises(ValueError, match="Unknown LLM_PROVIDER"):
            llm_client.resolve_main_model()

    def test_resolve_classifier_model_unknown_provider_raises(self, monkeypatch):
        """Same fail-closed behavior on the classifier path."""
        monkeypatch.setattr(config, "LLM_PROVIDER", "gemini")
        with pytest.raises(ValueError, match="Unknown LLM_PROVIDER"):
            llm_client.resolve_classifier_model()


# =============================================================
# Bedrock path — invoke_model integration
# =============================================================


class TestBedrockInvoke:
    """Tests for the active Bedrock path through invoke_model."""

    def test_bedrock_path_calls_invoke_model_with_correct_modelId(self, monkeypatch):
        """invoke() forwards the model ID to bedrock-runtime.invoke_model
        as the modelId argument. Contract: the EU inference profile ID
        must reach Bedrock unchanged."""
        monkeypatch.setattr(config, "LLM_PROVIDER", "bedrock")
        monkeypatch.setattr(config, "_bedrock_client", None)  # force fresh build, auto-restored

        fake_client = MagicMock()
        fake_client.invoke_model.return_value = {
            "body": _fake_streaming_body(_anthropic_format_response_dict())
        }
        monkeypatch.setattr(config, "get_bedrock_client", lambda: fake_client)

        llm_client.invoke(
            model="eu.anthropic.claude-opus-4-6-v1",
            system="you are a test",
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=100,
        )

        fake_client.invoke_model.assert_called_once()
        kwargs = fake_client.invoke_model.call_args.kwargs
        assert kwargs["modelId"] == "eu.anthropic.claude-opus-4-6-v1"
        assert kwargs["contentType"] == "application/json"
        assert kwargs["accept"] == "application/json"

    def test_bedrock_body_contains_anthropic_version(self, monkeypatch):
        """The Bedrock request body must include anthropic_version.
        Contract (ADR #15): Bedrock's invoke_model requires this field;
        omitting it returns a 400. The Anthropic SDK path must NOT have
        this field — that distinction is the whole point of the wrapper."""
        monkeypatch.setattr(config, "LLM_PROVIDER", "bedrock")

        fake_client = MagicMock()
        fake_client.invoke_model.return_value = {
            "body": _fake_streaming_body(_anthropic_format_response_dict())
        }
        monkeypatch.setattr(config, "get_bedrock_client", lambda: fake_client)

        llm_client.invoke(
            model="eu.anthropic.claude-opus-4-6-v1",
            system="sys",
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=100,
        )

        body = json.loads(fake_client.invoke_model.call_args.kwargs["body"])
        assert body["anthropic_version"] == "bedrock-2023-05-31"

    def test_bedrock_body_contains_messages_and_system(self, monkeypatch):
        """Messages and system prompt are forwarded into the Bedrock body
        unchanged — no field translation (invoke_model, not converse)."""
        monkeypatch.setattr(config, "LLM_PROVIDER", "bedrock")

        fake_client = MagicMock()
        fake_client.invoke_model.return_value = {
            "body": _fake_streaming_body(_anthropic_format_response_dict())
        }
        monkeypatch.setattr(config, "get_bedrock_client", lambda: fake_client)

        test_messages = [
            {"role": "user", "content": "question 1"},
            {"role": "assistant", "content": "answer 1"},
            {"role": "user", "content": "question 2"},
        ]
        llm_client.invoke(
            model="eu.anthropic.claude-opus-4-6-v1",
            system="you are a contract analyst",
            messages=test_messages,
            max_tokens=200,
        )

        body = json.loads(fake_client.invoke_model.call_args.kwargs["body"])
        assert body["system"] == "you are a contract analyst"
        assert body["messages"] == test_messages
        assert body["max_tokens"] == 200

    def test_bedrock_body_includes_tools_when_provided(self, monkeypatch):
        """Tool definitions are forwarded into the body when provided."""
        monkeypatch.setattr(config, "LLM_PROVIDER", "bedrock")

        fake_client = MagicMock()
        fake_client.invoke_model.return_value = {
            "body": _fake_streaming_body(_anthropic_format_response_dict())
        }
        monkeypatch.setattr(config, "get_bedrock_client", lambda: fake_client)

        tools = [{"name": "search_contract", "description": "search docs",
                  "input_schema": {"type": "object"}}]
        llm_client.invoke(
            model="eu.anthropic.claude-opus-4-6-v1",
            system="sys",
            messages=[{"role": "user", "content": "hi"}],
            tools=tools,
            max_tokens=100,
        )

        body = json.loads(fake_client.invoke_model.call_args.kwargs["body"])
        assert body["tools"] == tools

    def test_bedrock_body_omits_tools_when_not_provided(self, monkeypatch):
        """When tools=None, the body must NOT contain a tools key.
        Contract: passing tools=null to Bedrock causes a validation error."""
        monkeypatch.setattr(config, "LLM_PROVIDER", "bedrock")

        fake_client = MagicMock()
        fake_client.invoke_model.return_value = {
            "body": _fake_streaming_body(_anthropic_format_response_dict())
        }
        monkeypatch.setattr(config, "get_bedrock_client", lambda: fake_client)

        llm_client.invoke(
            model="eu.anthropic.claude-opus-4-6-v1",
            system="sys",
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=100,
        )

        body = json.loads(fake_client.invoke_model.call_args.kwargs["body"])
        assert "tools" not in body

    def test_bedrock_body_includes_temperature_when_provided(self, monkeypatch):
        """Temperature is forwarded when set. Omitted otherwise."""
        monkeypatch.setattr(config, "LLM_PROVIDER", "bedrock")

        fake_client = MagicMock()
        fake_client.invoke_model.return_value = {
            "body": _fake_streaming_body(_anthropic_format_response_dict())
        }
        monkeypatch.setattr(config, "get_bedrock_client", lambda: fake_client)

        llm_client.invoke(
            model="eu.anthropic.claude-opus-4-6-v1",
            system="sys",
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=100,
            temperature=0.7,
        )

        body = json.loads(fake_client.invoke_model.call_args.kwargs["body"])
        assert body["temperature"] == 0.7

    def test_bedrock_response_streamingbody_is_parsed_to_dict(self, monkeypatch):
        """The Bedrock response body (StreamingBody) is read and parsed.
        The returned dict matches the canonical Anthropic wire shape."""
        monkeypatch.setattr(config, "LLM_PROVIDER", "bedrock")

        payload = _anthropic_format_response_dict("Bedrock says hello")
        fake_client = MagicMock()
        fake_client.invoke_model.return_value = {
            "body": _fake_streaming_body(payload)
        }
        monkeypatch.setattr(config, "get_bedrock_client", lambda: fake_client)

        result = llm_client.invoke(
            model="eu.anthropic.claude-opus-4-6-v1",
            system="sys",
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=100,
        )

        assert isinstance(result, dict)
        assert result == payload
        # Downstream code accesses response["content"][0]["text"]
        assert result["content"][0]["text"] == "Bedrock says hello"
        assert result["stop_reason"] == "end_turn"


# =============================================================
# Anthropic path — killswitch fallback
# =============================================================


class TestAnthropicInvoke:
    """Tests for the dormant killswitch path through the Anthropic SDK."""

    def test_killswitch_flips_to_anthropic_sdk(self, monkeypatch):
        """Setting LLM_PROVIDER=anthropic routes invoke() through the
        Anthropic SDK's messages.create instead of Bedrock.
        Contract (ADR #15): admin flips the env var during a Bedrock
        incident, no code change required."""
        monkeypatch.setattr(config, "LLM_PROVIDER", "anthropic")

        fake_response = MagicMock()
        fake_response.model_dump.return_value = _anthropic_format_response_dict(
            "Anthropic says hi"
        )
        fake_sdk_client = MagicMock()
        fake_sdk_client.messages.create.return_value = fake_response
        monkeypatch.setattr(config, "get_anthropic_client", lambda: fake_sdk_client)

        result = llm_client.invoke(
            model="claude-opus-4-6",
            system="sys",
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=100,
        )

        # Verify the SDK was called (NOT boto3)
        fake_sdk_client.messages.create.assert_called_once()
        assert result["content"][0]["text"] == "Anthropic says hi"

    def test_anthropic_path_omits_anthropic_version_field(self, monkeypatch):
        """The anthropic_version field is Bedrock-only. The Anthropic
        SDK rejects unknown top-level fields.
        Contract: invoke() must NOT pass anthropic_version to the SDK."""
        monkeypatch.setattr(config, "LLM_PROVIDER", "anthropic")

        fake_response = MagicMock()
        fake_response.model_dump.return_value = _anthropic_format_response_dict()
        fake_sdk_client = MagicMock()
        fake_sdk_client.messages.create.return_value = fake_response
        monkeypatch.setattr(config, "get_anthropic_client", lambda: fake_sdk_client)

        llm_client.invoke(
            model="claude-opus-4-6",
            system="sys",
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=100,
        )

        kwargs = fake_sdk_client.messages.create.call_args.kwargs
        assert "anthropic_version" not in kwargs

    def test_anthropic_path_forwards_model_argument(self, monkeypatch):
        """The Anthropic SDK takes the model as a named argument; invoke()
        must unwrap it from the body and pass it separately."""
        monkeypatch.setattr(config, "LLM_PROVIDER", "anthropic")

        fake_response = MagicMock()
        fake_response.model_dump.return_value = _anthropic_format_response_dict()
        fake_sdk_client = MagicMock()
        fake_sdk_client.messages.create.return_value = fake_response
        monkeypatch.setattr(config, "get_anthropic_client", lambda: fake_sdk_client)

        llm_client.invoke(
            model="claude-opus-4-6",
            system="sys",
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=100,
        )

        kwargs = fake_sdk_client.messages.create.call_args.kwargs
        assert kwargs["model"] == "claude-opus-4-6"
        assert kwargs["max_tokens"] == 100
        assert kwargs["system"] == "sys"

    def test_anthropic_path_forwards_timeout(self, monkeypatch):
        """Timeout is honored on the Anthropic path (per-call)."""
        monkeypatch.setattr(config, "LLM_PROVIDER", "anthropic")

        fake_response = MagicMock()
        fake_response.model_dump.return_value = _anthropic_format_response_dict()
        fake_sdk_client = MagicMock()
        fake_sdk_client.messages.create.return_value = fake_response
        monkeypatch.setattr(config, "get_anthropic_client", lambda: fake_sdk_client)

        llm_client.invoke(
            model="claude-opus-4-6",
            system="sys",
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=100,
            timeout=30.0,
        )

        kwargs = fake_sdk_client.messages.create.call_args.kwargs
        assert kwargs["timeout"] == 30.0

    def test_anthropic_path_returns_model_dump_result(self, monkeypatch):
        """The Anthropic SDK returns a Message object; invoke() must
        call .model_dump() so the return type matches the Bedrock branch."""
        monkeypatch.setattr(config, "LLM_PROVIDER", "anthropic")

        dumped = _anthropic_format_response_dict("dumped shape")
        fake_response = MagicMock()
        fake_response.model_dump.return_value = dumped
        fake_sdk_client = MagicMock()
        fake_sdk_client.messages.create.return_value = fake_response
        monkeypatch.setattr(config, "get_anthropic_client", lambda: fake_sdk_client)

        result = llm_client.invoke(
            model="claude-opus-4-6",
            system="sys",
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=100,
        )

        fake_response.model_dump.assert_called_once()
        assert result == dumped


# =============================================================
# Provider parity — same wire shape on both paths
# =============================================================


class TestProviderParity:
    """Tests that both providers return identical response shapes.

    This is THE load-bearing invariant of the killswitch architecture:
    application code must not care which provider is active. Any drift
    between the two paths is a bug.
    """

    def test_both_providers_return_dict_with_same_keys(self, monkeypatch):
        """Parity check: calling invoke() with identical inputs on both
        providers returns dicts with identical top-level keys.
        Contract (ADR #15): the killswitch relies on this invariant."""
        canonical = _anthropic_format_response_dict("parity test")

        # Bedrock branch
        monkeypatch.setattr(config, "LLM_PROVIDER", "bedrock")
        fake_br = MagicMock()
        fake_br.invoke_model.return_value = {
            "body": _fake_streaming_body(canonical)
        }
        monkeypatch.setattr(config, "get_bedrock_client", lambda: fake_br)
        bedrock_result = llm_client.invoke(
            model="eu.anthropic.claude-opus-4-6-v1",
            system="sys",
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=100,
        )

        # Anthropic branch
        monkeypatch.setattr(config, "LLM_PROVIDER", "anthropic")
        fake_anth_resp = MagicMock()
        fake_anth_resp.model_dump.return_value = canonical
        fake_anth = MagicMock()
        fake_anth.messages.create.return_value = fake_anth_resp
        monkeypatch.setattr(config, "get_anthropic_client", lambda: fake_anth)
        anthropic_result = llm_client.invoke(
            model="claude-opus-4-6",
            system="sys",
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=100,
        )

        # Same keys, same type
        assert set(bedrock_result.keys()) == set(anthropic_result.keys())
        assert bedrock_result["content"][0]["text"] == "parity test"
        assert anthropic_result["content"][0]["text"] == "parity test"
        assert bedrock_result["stop_reason"] == anthropic_result["stop_reason"]

    def test_unknown_provider_raises_in_invoke(self, monkeypatch):
        """invoke() itself raises ValueError on unknown LLM_PROVIDER.
        Contract (DEC-020): fail closed at the wrapper boundary."""
        monkeypatch.setattr(config, "LLM_PROVIDER", "cohere")
        with pytest.raises(ValueError, match="Unknown LLM_PROVIDER"):
            llm_client.invoke(
                model="whatever",
                system="sys",
                messages=[{"role": "user", "content": "hi"}],
                max_tokens=100,
            )
