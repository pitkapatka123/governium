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

Timeout determinism (Cycle 2 — DEC-020 fail-closed support):
    Every documented timeout in the codebase (3s classifier, 5s name
    extraction, 8s translation, 60s Opus ingestion) only matters if the
    underlying SDK enforces it. The Anthropic SDK honors
    ``messages.create(timeout=N)`` natively. boto3's bedrock-runtime
    client does NOT honor a per-call timeout kwarg — you must configure
    ``botocore.config.Config(read_timeout=N, connect_timeout=5.0,
    retries={'max_attempts': 1})`` on the client itself.

    Per-call client recreation would add ~20-50 ms cold overhead per
    invocation. Instead we maintain a module-level singleton cache keyed
    by ``read_timeout`` seconds, mirroring the per-language lock pattern
    in ``pii.py::_load_spacy_model``. For the four canonical timeouts
    (3, 5, 8, 60) we end up with four cached clients for the lifetime
    of the Lambda container. A ``timeout=None`` call reuses the legacy
    no-timeout client from ``config.get_bedrock_client()`` so existing
    call sites (tests, paths that intentionally have no deadline) still
    behave identically.

    ``retries={'max_attempts': 1}`` disables botocore's default adaptive
    retry. A 5-second read_timeout under adaptive retry can expand to
    15-25 seconds of wall clock, which silently violates caller deadline
    budgets. DEC-020 fail-closed requires deterministic single-try
    semantics so caller timeouts are a hard upper bound.

    When the Bedrock read_timeout fires, boto3 raises
    ``botocore.exceptions.ReadTimeoutError`` (a subclass of
    ``botocore.exceptions.BotoCoreError``). The ``except Exception:``
    handlers in the call sites (router.py, classifier, ingest.py,
    pii_llm.py) already catch this — do not tighten those handlers to
    ``except ClientError:`` without also catching ReadTimeoutError, or
    the killswitch fail-closed contract regresses.
"""
import json
import logging
import threading
from typing import Any

from . import config

logger = logging.getLogger(__name__)


# ============================================================
# Bedrock per-timeout client cache
# ============================================================
# Cache of boto3 bedrock-runtime clients keyed by read_timeout seconds.
# Each unique timeout value creates exactly one cached client. For the
# four canonical timeouts in the codebase (3, 5, 8, 60) this means a
# maximum of four clients live for the Lambda container lifetime.
#
# Thread safety mirrors pii.py::_get_loading_lock: a short-lived guard
# lock protects the outer dict; per-timeout locks serialize builds so
# N concurrent first-time callers for the same timeout produce exactly
# one boto3.client() call, with the rest observing the published entry
# on re-check. Different timeouts build in parallel.
# ============================================================

_BEDROCK_TIMEOUT_CLIENTS: dict[float, object] = {}
_BEDROCK_TIMEOUT_LOCKS: dict[float, threading.Lock] = {}
_BEDROCK_TIMEOUT_LOCKS_GUARD = threading.Lock()


def _get_bedrock_timeout_lock(timeout_s: float) -> threading.Lock:
    """Return the per-timeout build lock, creating it lazily."""
    lock = _BEDROCK_TIMEOUT_LOCKS.get(timeout_s)
    if lock is not None:
        return lock
    with _BEDROCK_TIMEOUT_LOCKS_GUARD:
        lock = _BEDROCK_TIMEOUT_LOCKS.get(timeout_s)
        if lock is None:
            lock = threading.Lock()
            _BEDROCK_TIMEOUT_LOCKS[timeout_s] = lock
    return lock


def _get_bedrock_client_for_timeout(timeout_s: float):
    """Return a cached bedrock-runtime client configured for the given
    read timeout.

    Cache key is the timeout in seconds so each distinct deadline budget
    maps to its own client. Config is identical across cached clients
    except for ``read_timeout``: ``connect_timeout=5.0`` (Bedrock endpoint
    should be reachable in a handful of seconds; anything longer is a
    network-layer problem), ``retries={'max_attempts': 1}`` (disable
    adaptive retry so caller timeouts bound wall clock deterministically
    per DEC-020).

    Fail-closed (DEC-020): if boto3 or botocore import fails, or client
    construction raises, RuntimeError is raised unchanged. The caller
    must not silently fall through to another provider.
    """
    cached = _BEDROCK_TIMEOUT_CLIENTS.get(timeout_s)
    if cached is not None:
        return cached
    lock = _get_bedrock_timeout_lock(timeout_s)
    with lock:
        cached = _BEDROCK_TIMEOUT_CLIENTS.get(timeout_s)
        if cached is not None:
            return cached
        try:
            import boto3
            from botocore.config import Config as BotoConfig
            client = boto3.client(
                "bedrock-runtime",
                region_name=config.AWS_REGION,
                config=BotoConfig(
                    read_timeout=timeout_s,
                    connect_timeout=5.0,
                    retries={"max_attempts": 1, "mode": "standard"},
                ),
            )
        except Exception as e:
            logger.error(
                "Failed to build Bedrock client with timeout=%ss: %s",
                timeout_s, e,
            )
            raise RuntimeError(
                f"Failed to build Bedrock runtime client with "
                f"read_timeout={timeout_s}s in region "
                f"{config.AWS_REGION}. Lambda cannot invoke LLM. "
                f"Error: {e}"
            ) from e
        _BEDROCK_TIMEOUT_CLIENTS[timeout_s] = client
        return client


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
        timeout: optional per-call timeout in seconds. Honored on BOTH
            providers (Cycle 2 fix — previously silently ignored on
            Bedrock). On Anthropic, forwarded to ``messages.create(
            timeout=N)``. On Bedrock, mapped to a cached
            ``botocore.config.Config(read_timeout=N, connect_timeout=5.0,
            retries={'max_attempts': 1})`` client. When None, uses the
            legacy no-timeout client from ``config.get_bedrock_client()``.
            See ``_get_bedrock_client_for_timeout`` above.

    Raises:
        RuntimeError: if the active provider client cannot be built
            (see config.get_bedrock_client / config.get_anthropic_client).
        ValueError: if LLM_PROVIDER is neither "bedrock" nor "anthropic".
        botocore.exceptions.ReadTimeoutError: on Bedrock read-timeout
            expiry. Callers in router.py / compliance.py / ingest.py /
            pii_llm.py catch this under ``except Exception``. Do not
            tighten those handlers without updating this contract.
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
        return _invoke_bedrock(model, body, timeout=timeout)
    if config.LLM_PROVIDER == "anthropic":
        return _invoke_anthropic(model, body, timeout=timeout)
    raise ValueError(f"Unknown LLM_PROVIDER: {config.LLM_PROVIDER}")


def _invoke_bedrock(
    model: str, body: dict[str, Any], timeout: float | None = None
) -> dict[str, Any]:
    """
    Invoke the active Bedrock model via boto3 invoke_model.

    Bedrock requires the anthropic_version field in the body. Everything
    else is the standard Anthropic Messages API wire format, which is why
    ADR #15 picked invoke_model over converse — zero field translation.

    Timeout handling (Cycle 2): when ``timeout`` is provided, pick up a
    cached client configured with ``botocore.config.Config(
    read_timeout=timeout, connect_timeout=5.0,
    retries={'max_attempts': 1})``. When None, use the legacy shared
    client with no per-call read deadline. The cache lives in this
    module so both paths (timeout-bound, unbounded) are thread-safe
    across Lambda warm-container concurrency.
    """
    bedrock_body = dict(body)
    bedrock_body["anthropic_version"] = "bedrock-2023-05-31"

    if timeout is None:
        client = config.get_bedrock_client()
    else:
        client = _get_bedrock_client_for_timeout(float(timeout))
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
