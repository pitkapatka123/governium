"""
Provider-agnostic LLM client (ADR #15 — Bedrock killswitch).

This module is the ONLY place in the codebase that knows which LLM
provider is active. Call sites (agent.py, orchestrator.py, reranker.py)
import invoke() from here and pass Anthropic Messages API format
inputs; they never touch the boto3 or anthropic SDKs directly.

WHY this abstraction exists:
    The product used to reach Anthropic's api.anthropic.com directly over
    HTTPS, shipping customer data to a US-hosted endpoint. ADR #15 routes
    all LLM traffic through AWS Bedrock in eu-central-1 via EU cross-
    region inference profiles (zero US routing, Schrems II compliant).

    The user explicitly requires a future admin-toggleable killswitch so
    production can flip back to the direct Anthropic path if Bedrock has
    an incident. This wrapper is the mechanism: flip the LLM_PROVIDER
    env var and the next invocation uses the other provider — no code
    change required.

WHY invoke_model and not converse:
    Bedrock's invoke_model API for Anthropic models accepts the exact
    same JSON wire format as api.anthropic.com/v1/messages, with one
    extra top-level field: anthropic_version: "bedrock-2023-05-31".
    The converse API uses AWS-normalised field names
    (inferenceConfig.maxTokens etc.) that would require per-provider
    request translation — unacceptable for the killswitch architecture.
    invoke_model keeps both providers consuming identical request bodies,
    so the killswitch is a one-line provider swap.

WHY a dict response, not a typed object:
    The Anthropic SDK's Message object exposes .content, .stop_reason,
    .usage, .model etc. as attributes. Bedrock's invoke_model returns a
    raw HTTP body containing the same fields as JSON keys. Normalising
    on an Anthropic-format dict means:
      1. We don't have to build a fake Message class.
      2. Call sites that previously did response.content[0].text now
         do response["content"][0]["text"] — a one-line refactor per
         call site rather than a per-provider adapter.
      3. The wrapper's output shape IS the wire format, so tests can
         build fixtures with literal dicts without touching any SDK.

Fail-closed posture (DEC-020):
    If the active provider cannot be contacted, invoke() raises. It does
    NOT silently try the other provider. The killswitch is an explicit
    admin action, not an implicit retry. A degraded Lambda that silently
    swaps providers on transient errors would hide infrastructure
    problems.
"""
import json
import logging
from typing import Any

from . import config

logger = logging.getLogger(__name__)


def resolve_main_model() -> str:
    """
    Return the main-reasoning model ID appropriate for the active provider.

    Call sites that previously imported MAIN_MODEL from config and passed
    it into messages.create() now call this helper. It picks the Bedrock
    EU inference profile ID or the direct-Anthropic model ID based on
    LLM_PROVIDER. This keeps the provider branch in one place — call
    sites stay provider-agnostic.
    """
    if config.LLM_PROVIDER == "bedrock":
        return config.MAIN_MODEL
    if config.LLM_PROVIDER == "anthropic":
        return config.MAIN_MODEL_ANTHROPIC
    raise ValueError(f"Unknown LLM_PROVIDER: {config.LLM_PROVIDER}")


def resolve_classifier_model() -> str:
    """
    Return the classifier/reranker model ID appropriate for the active
    provider. Same logic as resolve_main_model() but for Sonnet.
    """
    if config.LLM_PROVIDER == "bedrock":
        return config.CLASSIFIER_MODEL
    if config.LLM_PROVIDER == "anthropic":
        return config.CLASSIFIER_MODEL_ANTHROPIC
    raise ValueError(f"Unknown LLM_PROVIDER: {config.LLM_PROVIDER}")


def invoke(
    *,
    model: str,
    system: str,
    messages: list,
    tools: list | None = None,
    max_tokens: int,
    temperature: float | None = None,
    stop_sequences: list | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """
    Provider-agnostic LLM call.

    Accepts Anthropic Messages API format inputs and returns an
    Anthropic-format response dict. The shape of the returned dict is
    identical across providers:

        {
            "id": "msg_...",
            "type": "message",
            "role": "assistant",
            "model": "...",
            "content": [
                {"type": "text", "text": "..."},
                {"type": "tool_use", "id": "...", "name": "...", "input": {...}}
            ],
            "stop_reason": "end_turn" | "tool_use" | "max_tokens" | ...,
            "stop_sequence": null | "...",
            "usage": {"input_tokens": N, "output_tokens": N}
        }

    This is exactly what Bedrock's invoke_model returns as JSON inside
    the HTTP body, and what anthropic.Anthropic().messages.create().
    model_dump() returns. Call sites unwrap fields by key.

    Arguments:
        model: provider-specific model ID. Use resolve_main_model() /
            resolve_classifier_model() to pick the right one for the
            active provider.
        system: system prompt text (not a list of blocks).
        messages: list of message dicts in Anthropic format.
        tools: optional tool definitions in Anthropic tool-use format.
        max_tokens: hard output cap (required by Anthropic + Bedrock).
        temperature: optional sampling temperature.
        stop_sequences: optional stop strings.
        timeout: optional per-call timeout in seconds. Only honoured on
            the dormant Anthropic path (boto3 client-level timeouts
            control the Bedrock path). Bedrock ignores this argument.

    Raises:
        RuntimeError: if the active provider client cannot be built
            (see config.get_bedrock_client / config.get_anthropic_client).
        ValueError: if LLM_PROVIDER is neither "bedrock" nor "anthropic".
        Provider-specific exceptions: propagated unchanged. The caller
            decides whether to retry or fail.
    """
    body: dict[str, Any] = {
        "system": system,
        "messages": messages,
        "max_tokens": max_tokens,
    }
    if tools:
        body["tools"] = tools
    if temperature is not None:
        body["temperature"] = temperature
    if stop_sequences:
        body["stop_sequences"] = stop_sequences

    if config.LLM_PROVIDER == "bedrock":
        return _invoke_bedrock(model, body)
    if config.LLM_PROVIDER == "anthropic":
        return _invoke_anthropic(model, body, timeout=timeout)
    raise ValueError(f"Unknown LLM_PROVIDER: {config.LLM_PROVIDER}")


def _invoke_bedrock(model: str, body: dict[str, Any]) -> dict[str, Any]:
    """
    Invoke the active Bedrock model via boto3 invoke_model.

    Bedrock requires the anthropic_version field in the body. Everything
    else is the standard Anthropic Messages API wire format, which is why
    ADR #15 picked invoke_model over converse — zero field translation.
    """
    bedrock_body = dict(body)
    bedrock_body["anthropic_version"] = "bedrock-2023-05-31"

    client = config.get_bedrock_client()
    response = client.invoke_model(
        modelId=model,
        body=json.dumps(bedrock_body),
        contentType="application/json",
        accept="application/json",
    )
    # invoke_model returns a StreamingBody under "body". Read once and
    # parse. Bedrock streams this as a single chunk for non-streaming
    # calls; the StreamingBody can only be read once, so we read-and-
    # parse immediately and hand the dict back.
    raw = response["body"].read()
    return json.loads(raw)


def _invoke_anthropic(
    model: str, body: dict[str, Any], timeout: float | None = None
) -> dict[str, Any]:
    """
    Invoke the Anthropic SDK directly (dormant killswitch path).

    The Anthropic SDK rejects unknown top-level fields, so we must NOT
    include anthropic_version here — that field is Bedrock-only.

    Returns the SDK response as a dict via model_dump() so the shape
    matches the Bedrock branch exactly. Call sites are provider-agnostic.
    """
    client = config.get_anthropic_client()
    kwargs = dict(body)
    if timeout is not None:
        kwargs["timeout"] = timeout
    response = client.messages.create(model=model, **kwargs)
    return response.model_dump()
