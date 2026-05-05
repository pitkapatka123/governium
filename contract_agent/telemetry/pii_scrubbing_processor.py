"""
Sprint 2 W1 — design-003 PiiScrubbingSpanProcessor.

Strict-whitelist OpenTelemetry SpanProcessor that redacts every span
attribute whose key is NOT in an explicit ALLOWED set, plus every
event whose name carries user-content-derived data.

Why strict whitelist (NOT detect-and-replace):
  - Per-span Sonnet PII detection cost (~$0.001 + ~300 ms) is
    incompatible with observability hot-path frequency.
  - Detection-and-replace has residue: any pattern that detection
    misses leaks. Strict whitelist eliminates the residue class.
  - Forward-compat for new Strands SDK versions: new attribute keys
    are redacted by default until reviewed (design-003 §G).

Sacrificed: observability fidelity. The actual prompt, response,
and tool call content are redacted. What survives:
  - Model ID, token counts, latency, span name, span kind.
  - Tool name, tool call ID (deterministic / random — not user-derived).
  - HTTP / status / latency attributes.
This is enough for aggregate observability (P50/P99 latency by
tenant, tool-call distribution, retry rate) but NOT enough for
per-request forensics. For that, the operator reads the audit-record
DynamoDB row + CloudWatch logs (design-003 §"Consequences").

Layer composition (design-003 sub-decision E):
  - L1 (this processor) — LOAD-BEARING strict-whitelist redaction.
    Runs strictly before any exporter sees the span.
  - L2 — ADOT collector targeted-key deletion (infra-engineer
    territory; documentary defense-in-depth, NOT load-bearing).
"""
from __future__ import annotations

import logging
from typing import Any

from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor

logger = logging.getLogger(__name__)


# ============================================================
# Allowed attribute keys (the SAFE list)
# ============================================================
# Every span attribute whose key is NOT in this set gets its value
# replaced with the literal string "<redacted>". A new Strands
# semconv version adding a new attribute key (e.g.,
# `gen_ai.thinking_messages` carrying chain-of-thought) is REDACTED
# by default until explicitly added to this set.
#
# Maintenance: review on every Strands version bump per design-004's
# CVE-monitoring checklist (design-003 §G + design-004 §D).
_ALLOWED_ATTR_KEYS: frozenset[str] = frozenset(
    {
        # gen_ai semconv — provider/model identity (safe metadata)
        "gen_ai.system",
        "gen_ai.request.model",
        "gen_ai.response.model",
        "gen_ai.request.id",
        "gen_ai.response.id",
        "gen_ai.response.finish_reasons",
        # gen_ai semconv — token usage (numeric counts, no content)
        "gen_ai.usage.input_tokens",
        "gen_ai.usage.output_tokens",
        "gen_ai.usage.total_tokens",
        "gen_ai.usage.completion_tokens",
        "gen_ai.usage.prompt_tokens",
        # gen_ai semconv — tool identity (deterministic Python function
        # name + random UUID; never user-content-derived per spike §4.3)
        "gen_ai.tool.name",
        "gen_ai.tool.call.id",
        "gen_ai.tool.type",
        "gen_ai.operation.name",
        # generic OTel resource / span identity
        "service.name",
        "service.namespace",
        "service.instance.id",
        "service.version",
        "telemetry.sdk.name",
        "telemetry.sdk.version",
        "telemetry.sdk.language",
        # HTTP / status / latency — safe for observability
        "http.method",
        "http.status_code",
        "http.url",
        "http.target",
        "http.scheme",
        "http.host",
        "http.user_agent",
        "rpc.method",
        "rpc.service",
        "rpc.system",
        # Lambda / AWS metadata (request IDs, function name)
        "faas.invocation_id",
        "faas.id",
        "faas.name",
        "faas.version",
        "aws.region",
        "aws.request_id",
        "cloud.region",
        "cloud.provider",
        "cloud.platform",
    }
)

# Event names whose `event_attributes` carry user-content-derived data.
# OTel events are redacted via attribute substitution at on_end time.
_SCRUBBED_EVENT_NAMES: frozenset[str] = frozenset(
    {
        "gen_ai.user.message",
        "gen_ai.assistant.message",
        "gen_ai.system.message",
        "gen_ai.tool.message",
        "gen_ai.choice",
    }
)


# Sentinel values placed where redaction occurred.
_REDACTED_LITERAL = "<redacted>"
_SCRUBBER_FAILED_KEY = "gen_ai.scrubber_failed"


class PiiScrubbingSpanProcessor(SpanProcessor):
    """Strict-whitelist redaction SpanProcessor.

    Runs at `on_end` (design-003 sub-decision A — before any exporter
    sees the span). Mutates the span's attribute map in-place,
    replacing every non-allowed attribute's value with `<redacted>`.
    Events whose name is in `_SCRUBBED_EVENT_NAMES` have ALL their
    attributes redacted similarly.

    Failure mode (design-003 sub-decision D):
      If the redaction itself raises, the span emerges with a single
      marker attribute `gen_ai.scrubber_failed = True` and ALL other
      attributes / events emptied. This is fail-CLOSED-on-PII-leak
      AND fail-OPEN-on-observability — the span continues down the
      processor chain so the observability backend records that
      something broke, but no PII can possibly leak.
    """

    # design-003 sub-decision E — the processor MUST be registered
    # BEFORE any exporter-bearing processor on the same TracerProvider.
    # bootstrap.install_telemetry() enforces this.

    def __init__(
        self,
        *,
        allowed_attr_keys: frozenset[str] = _ALLOWED_ATTR_KEYS,
        scrubbed_event_names: frozenset[str] = _SCRUBBED_EVENT_NAMES,
        redacted_literal: str = _REDACTED_LITERAL,
    ) -> None:
        """Construct with optional override sets (for testing).

        Production use is the no-arg form which uses the module-level
        defaults. Tests can pass narrowed sets to exercise specific
        attribute-key behavior.
        """
        self._allowed_attr_keys = allowed_attr_keys
        self._scrubbed_event_names = scrubbed_event_names
        self._redacted_literal = redacted_literal

    def on_start(
        self,
        span: Any,
        parent_context: Any | None = None,
    ) -> None:
        """No-op at start. Redaction happens at on_end so all attributes
        and events that landed during the span lifecycle are caught.
        """
        # design-003 sub-decision A — on_end is the redaction point.
        # on_start would catch initial attributes only; later
        # set_attribute calls during the span lifecycle would not
        # be redacted. on_end captures everything.
        return None

    def on_end(self, span: ReadableSpan) -> None:  # noqa: N802
        """Redact span attributes + events strictly-whitelist style.

        OTel's `ReadableSpan` interface is read-only by contract, but
        the underlying SDK `Span` instance exposes a mutable
        `_attributes` BoundedAttributes mapping. Mutation here is the
        standard pattern for in-process redaction processors (see
        opentelemetry-instrumentation projects in the wild).
        """
        try:
            self._redact(span)
        except Exception as exc:  # pylint: disable=broad-except
            # design-003 sub-decision D — fail-closed on PII leak,
            # fail-open on observability. Never propagate; never let
            # a buggy scrubber crash the Lambda.
            logger.warning(
                "PiiScrubbingSpanProcessor failed on span %r: %s. "
                "Replacing all attributes with scrubber_failed marker. "
                "No PII content propagates.",
                getattr(span, "name", "<unknown>"),
                exc,
            )
            self._fail_closed(span)

    def _redact(self, span: ReadableSpan) -> None:
        """Walk span attributes + events; redact non-whitelisted keys."""
        # 1. Attributes — mutate every non-allowed key's value to the
        #    redacted literal.
        attrs = getattr(span, "_attributes", None)
        if attrs is not None:
            for key in list(attrs.keys()):
                if key not in self._allowed_attr_keys:
                    attrs[key] = self._redacted_literal

        # 2. Events — for events whose name is in the scrubbed set,
        #    redact every attribute on that event. The OTel SDK stores
        #    events as a list of Event named-tuples on `_events`; each
        #    Event has a `.attributes` field that is a BoundedAttributes
        #    mapping (mutable) or None.
        events = getattr(span, "_events", None)
        if events is not None:
            for event in events:
                if getattr(event, "name", None) not in self._scrubbed_event_names:
                    continue
                event_attrs = getattr(event, "attributes", None)
                if event_attrs is None:
                    continue
                for key in list(event_attrs.keys()):
                    event_attrs[key] = self._redacted_literal

    def _fail_closed(self, span: ReadableSpan) -> None:
        """Strip every attribute + every event, leave only the
        scrubber_failed marker. Any leak path is closed.
        """
        attrs = getattr(span, "_attributes", None)
        if attrs is not None:
            keys_to_clear = list(attrs.keys())
            for key in keys_to_clear:
                # We cannot trust del; some BoundedAttributes
                # implementations forbid it. Replace with redacted
                # literal for every key, then add marker.
                attrs[key] = self._redacted_literal
            attrs[_SCRUBBER_FAILED_KEY] = True
        events = getattr(span, "_events", None)
        if events is not None:
            for event in events:
                event_attrs = getattr(event, "attributes", None)
                if event_attrs is None:
                    continue
                for key in list(event_attrs.keys()):
                    event_attrs[key] = self._redacted_literal

    def shutdown(self) -> None:
        """No resources to release."""
        return None

    def force_flush(self, timeout_millis: int = 30000) -> bool:  # noqa: ARG002
        """No buffered state. Always returns True."""
        return True
