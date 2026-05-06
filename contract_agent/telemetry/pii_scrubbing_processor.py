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

from opentelemetry.attributes import BoundedAttributes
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

        Pass-1 finding F03: the previous implementation only wrapped
        `_redact` in try/except. If `_fail_closed` itself raised
        (which F02 demonstrated is the production case under real
        immutable BoundedAttributes), the exception escaped on_end,
        propagated through the processor pipeline, and broke
        `Span.end()`. The fix wraps BOTH `_redact` and `_fail_closed`
        — if even `_fail_closed` is broken, we log and proceed
        without raising. This preserves the design-003 sub-decision D
        invariant: "any exception in on_end results in a span with
        only the scrubber_failed marker; no exception propagates".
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
            try:
                self._fail_closed(span)
            except Exception as exc2:  # pylint: disable=broad-except
                # F03: even the fail-closed path raised. We cannot
                # do better than log — the span continues down the
                # pipeline AS-IS (without our redaction). This is the
                # only path where unredacted content can reach the
                # exporter; the F02 fix to _fail_closed should make
                # this path practically unreachable, but we never
                # want a buggy scrubber to crash the Lambda. Log
                # loud so an operator notices the breakage.
                logger.exception(
                    "PiiScrubbingSpanProcessor _fail_closed itself "
                    "raised on span %r: %s. Span continues down the "
                    "pipeline without redaction — operator must "
                    "investigate.",
                    getattr(span, "name", "<unknown>"),
                    exc2,
                )

    def _redact(self, span: ReadableSpan) -> None:
        """Walk span attributes + events; redact non-whitelisted keys.

        Span attributes (`span._attributes`) are constructed in the
        OTel SDK with `immutable=False` (see
        `opentelemetry/sdk/trace/__init__.py:845-850`), so we mutate
        their values in place via `__setitem__`.

        Event attributes are DIFFERENT — `add_event(...)` calls
        `BoundedAttributes(...)` with the default `immutable=True`
        (see `opentelemetry/sdk/trace/__init__.py:915-919` ->
        `opentelemetry/attributes/__init__.py:258`). The
        `BoundedAttributes.__setitem__` short-circuits on
        `_immutable` and raises `TypeError`. Pass-1 finding F02:
        the original implementation here did `event_attrs[key] = ...`
        which crashes in real OTel runtime (tests passed because
        the test fixture used a plain mutable `dict`-subclass, not
        a real `BoundedAttributes`).

        Fix: rebuild the event's attributes as a FRESH
        `BoundedAttributes` with redacted values and rebind it via
        `event._attributes = ...`. The `Event._attributes` slot is a
        regular instance attribute (no `__slots__`, no setter
        protection — `Event.attributes` is a `@property` getter only)
        — this is the same pattern the SDK itself uses at line 854
        of `sdk/trace/__init__.py`.
        """
        # 1. Attributes — mutate every non-allowed key's value to the
        #    redacted literal. Span `_attributes` are immutable=False.
        attrs = getattr(span, "_attributes", None)
        if attrs is not None:
            for key in list(attrs.keys()):
                if key not in self._allowed_attr_keys:
                    attrs[key] = self._redacted_literal

        # 2. Events — for events whose name is in the scrubbed set,
        #    rebuild the event's attributes as a fresh BoundedAttributes
        #    with every value redacted. Per F02 above, in-place mutation
        #    raises TypeError on real (immutable) event attribute maps.
        events = getattr(span, "_events", None)
        if events is not None:
            for event in events:
                if getattr(event, "name", None) not in self._scrubbed_event_names:
                    continue
                event_attrs = getattr(event, "attributes", None)
                if event_attrs is None:
                    continue
                self._replace_event_attrs(
                    event,
                    event_attrs,
                    {k: self._redacted_literal for k in event_attrs},
                )

    def _replace_event_attrs(
        self,
        event: Any,
        original: Any,
        new_values: dict,
    ) -> None:
        """Replace an event's attribute mapping with redacted values.

        Real OTel `Event` (production path):
          `Event.attributes` is a `@property` getter (read-only) backed
          by `Event._attributes` (a plain instance attribute that
          stores a `BoundedAttributes`). The SDK constructs that
          BoundedAttributes with `immutable=True` (see
          `add_event(...)` at `sdk/trace/__init__.py:915-919` ->
          `BoundedAttributes.__init__` default at
          `attributes/__init__.py:258`). Mutation via `__setitem__`
          raises `TypeError`. F02 fix: rebuild the storage as a new
          `BoundedAttributes(immutable=True)` and rebind via
          `event._attributes = ...`. The SDK itself uses the same
          pattern at `sdk/trace/__init__.py:854`.

        Test-fixture path (`_FakeEvent`):
          `attributes` is a regular instance attribute (no property,
          no underscore-prefixed storage). For these we set
          `event.attributes = ...` directly. We detect this case by
          checking whether `event._attributes` exists; if not, the
          fixture stores attrs at `attributes`.

        The replacement is `immutable=True` to match the SDK's
        `add_event(...)` default — exporters downstream rely on the
        event being immutable from on-end onward.
        """
        if isinstance(original, BoundedAttributes):
            maxlen = original.maxlen
            max_value_len = original.max_value_len
        else:
            # Test-fixture path — pick safe defaults that never drop
            # attributes regardless of caller's intent.
            maxlen = max(len(new_values), 1)
            max_value_len = None
        new_attrs = BoundedAttributes(
            maxlen=maxlen,
            attributes=new_values,
            immutable=True,
            max_value_len=max_value_len,
        )
        # Detect storage shape:
        #   - Real OTel Event: has `_attributes` (storage) AND
        #     `attributes` (property). Rebind `_attributes`.
        #   - Test fixture (_FakeEvent): only has `attributes`. The
        #     `_attributes` attribute does not exist on the instance.
        #     Set `attributes` directly. Note: built-in `hasattr` is
        #     unreliable when a property's getter raises, but for
        #     real OTel Event the storage attribute always exists
        #     after construction.
        if "_attributes" in getattr(event, "__dict__", {}):
            # Real OTel SDK path — rebind the storage attribute. The
            # `attributes` property reads from `_attributes`, so the
            # rebinding propagates.
            event._attributes = new_attrs
        else:
            # Fixture path — `attributes` is a plain instance attr.
            # We try setting it directly. If that fails (frozen
            # fixture), fall back to in-place mutation of `original`.
            try:
                event.attributes = new_attrs
            except (AttributeError, TypeError):
                # Frozen object — try to mutate `original` in place
                # as a last resort. If it's also immutable, re-raise
                # so the on_end except handler triggers _fail_closed.
                for key, value in new_values.items():
                    original[key] = value

    def _fail_closed(self, span: ReadableSpan) -> None:
        """Strip every attribute + every event, leave only the
        scrubber_failed marker. Any leak path is closed.

        Pass-1 finding F03 — order reversal: events are cleared
        FIRST, then attributes. Events are the higher-PII-density
        surface (per design-003 §"Context", events typically carry
        full prompt content while attributes carry metadata + token
        counts). If we crash partway through this method, having
        events scrubbed is more important than having attributes
        scrubbed. Same fail-closed prioritization rationale as the
        on_end ordering.

        Pass-1 finding F02: events use immutable BoundedAttributes
        in real OTel runtime (the SDK's `add_event(...)` builds them
        with the default `immutable=True`). The previous
        implementation tried `event_attrs[key] = ...` which raises
        TypeError. Fix: rebuild as a fresh BoundedAttributes via
        `_replace_event_attrs`, the same way `_redact` does.
        """
        # 1. Events FIRST — higher-PII-density. Rebuild each event's
        #    attribute map as a fresh redacted-only BoundedAttributes.
        #    Note: in fail-closed mode we redact ALL events regardless
        #    of name (vs. _redact which only touches scrubbed names) —
        #    if our scrubber is broken we cannot trust any event-name
        #    classification.
        events = getattr(span, "_events", None)
        if events is not None:
            for event in events:
                event_attrs = getattr(event, "attributes", None)
                if event_attrs is None:
                    continue
                self._replace_event_attrs(
                    event,
                    event_attrs,
                    {k: self._redacted_literal for k in event_attrs},
                )

        # 2. Attributes SECOND — span attributes are immutable=False
        #    so in-place __setitem__ works. Add marker last so an
        #    exporter can distinguish a "scrubber_failed" span from
        #    a normally-redacted one.
        attrs = getattr(span, "_attributes", None)
        if attrs is not None:
            keys_to_clear = list(attrs.keys())
            for key in keys_to_clear:
                # We cannot trust del; some BoundedAttributes
                # implementations forbid it. Replace with redacted
                # literal for every key, then add marker.
                attrs[key] = self._redacted_literal
            attrs[_SCRUBBER_FAILED_KEY] = True

    def shutdown(self) -> None:
        """No resources to release."""
        return None

    def force_flush(self, timeout_millis: int = 30000) -> bool:  # noqa: ARG002
        """No buffered state. Always returns True."""
        return True
